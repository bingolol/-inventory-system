"""所得税正规更正流程 — 命令层 fixture 验证（T4 / P1-1，T2b 合并后适配事实世界）

用 fixture 验证主会话核实的机制假设，全部断言取引擎/命令算出的目标值
（不硬编码更正后税额；利润/收入/成本凭证是场景输入，不属于税额断言）：

1. 真实认证的 HTTP 月结：未申报原期间明确核对原券后 force 重算；已经申报的
   历史期间禁止自动 force，另行明确批准反月结，再正常重结（12 月含 4103→4104 年结重做）；
2. TaxAccrualEngine delta 机制：目标 − 已计提（缴款 payment 来源不计入）→
   正差额 TAX_INCOME / 负差额 TAX_INCOME_REVERSAL；幂等键带
   「目标:差额:同向次数」后缀（G-T4-1 修复）：同状态重复执行 delta 归零不叠加，
   差额变化时新键入账，累计收敛到目标；
3. 月结传 is_prior_year=False：跨年补结历史属期仍记属期日期，不走 6901；
4. 资格未核实（事实行缺行或 pending_review）时 force 重跑被
   INCOME_TAX_QUALIFICATION_PENDING 闸门拦截且无任何凭证副作用。

资格事实种值（T2b 接线后所得税资格以属期事实行为唯一真相源，
Account.employee_count_l3/total_assets_l3 不再参与判定）：
factories.ensure_default_account 会幂等种默认「已核实符合」事实（10 人/100 万，
覆盖 2024–2026 全口径），场景按需用 clear_qualification_facts / seed_qualification_fact
显式布置本用例的事实态。2025 annual 用 bigboss 认可的核实数值（1 人/1800 元/
非限制/小微是）；2026 Q1/Q2 人数与小微勾选照票面（1 人/是），资产/行业取
**fixture 测试值**（1800 元/非限制）补齐到法定三项——真实 2026 核实依据
（预缴表资产总额、行业判定）待 bigboss 从原表补齐后才能实际更正；
资料缺项时 resolver 判 PENDING、月结被拦，该行为本身是对的（另行验证）。

初始 25% 口径计提（模拟凭证 87/90/92 形状：2025-12 计提、2026-01 计提、
2026-02 冲回）在资格待核（delta==0 放行）下布置；金额取 IncomeTaxEngine 待核
参考值（tax_payable_l2，即 25% 口径），不硬编码税额；source_id 用独立自定义键
（模拟历史人工/旧系统入账身份，与引擎幂等键分叉——真实模拟库的历史凭证正是
自带单据号而不是引擎键），「原凭证保留」语义由此可断言。

回归覆盖：#6（保留审计 + 传递损益/年结 + 幂等）、#7（申报/实缴/垫付/银行
事实原样）、待核拦截；G-T4-1 修复后同向/反向/重复三类更正场景全断言。

注意：integration conftest 的库重置是类级——场景之间不得共享布置数据，
每个场景自成一个类；类内方法按定义顺序共享同一份布置（test_01 布置 →
后续断言）。
"""
from datetime import date, datetime
from decimal import Decimal

import models
import models_finance
from engine_income_tax import IncomeTaxEngine
from errors import ErrorCode
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import (
    api_create_bank_account, api_create_customer, api_create_product, api_create_sale,
    clear_qualification_facts,
    ensure_default_account,
    seed_qualification_fact,
)
from helpers import get_account_id, get_entity_id, make_headers, uniq
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_month_end_shared_check_485 import _preview as _month_preview, _post_close
from tests.integration.test_tax_payment_registration import _seed_income_tax_declaration
from utils import Q2
from utils.period import period_end_date, period_hash
from utils.price import ROUND_HALF_UP

TAX_FAMILY_SOURCE_TYPES = (
    EntityType.TAX_INCOME.value,
    EntityType.TAX_INCOME_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_REVERSAL.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE.value,
    EntityType.TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL.value,
)


# ───────────────────────────── 布置与读取助手 ─────────────────────────────


def _ledger(db, code="test"):
    return db.query(Ledger).filter(Ledger.code == code).one()


def _make_pending_account(db):
    """资格待核态：清空默认资格事实（factories 默认种 2024–2026 已核实符合行，
    不清空会覆盖本场景的待核 25% 时代）。T2b 接线后资格以事实行为真相源，
    缺行即待核，不拿 Account 当前值顶数（G-40）。"""
    acc = ensure_default_account(db, account_id=1)
    clear_qualification_facts(db)
    return acc


def _headers():
    return make_headers("user", account_id=get_account_id())


def _post(client, path, payload):
    response = client.post(path, headers=_headers(), json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _seed_profit(db, client, day, revenue="0", cost="0"):
    """Record real isolated business inputs. Zero-rate synthetic service
    invoices keep VAT effects separate from this income-tax correction; a
    genuine management expense lowers profit without inventing inventory.
    """
    day = day.date().isoformat()
    sale_id = None
    if Decimal(revenue) != 0:
        label = "合成所得税更正服务客户-" + uniq("CIT")
        product_id, _ = api_create_product(client, _headers(), track_inventory=False, category="服务")
        customer_id, _ = api_create_customer(client, _headers(), name=label)
        sale_id, _ = api_create_sale(
            client, _headers(), product_id, customer_id, qty=1,
            unit_price=Decimal(revenue), tax_rate=0, business_date=day,
            partner_id=customer_id, counterparty_name=label, buyer_name=label,
        )
        db.expire_all()
        assert db.get(models.SaleOrder, sale_id).total_price_l1 == Decimal(revenue)
    if Decimal(cost) != 0:
        _post(client, "/api/expenses", {
            "category": "办公用品", "functional_category": "管理费用",
            "expense_date": day, "amount": cost, "payment_method": "company",
            "request_id": uniq("CIT_COST"), "description": "合成真实办公费用",
        })
    db.expire_all()
    return sale_id


def _seed_historical_tax_move(db, period, reverse, amount, tag):
    """直写一笔历史所得税计提/冲回凭证（模拟凭证 87/90/92 形状）。

    历史凭证自带独立单据身份（自定义 tag 的 period_hash），不是引擎幂等键——
    真实模拟库里 87/90/92 是旧系统/人工入账，source 身份与引擎键分叉。
    金额来自调用方用 IncomeTaxEngine 待核参考值算出的差额，不硬编码。
    """
    move_type = (EntityType.TAX_INCOME_REVERSAL.value if reverse
                 else EntityType.TAX_INCOME.value)
    _, close_dt = _period_bounds(period)
    from finance_integration import post_journal
    from test_support.period_source import explicit_test_period_id
    source_period_id = explicit_test_period_id(db, 1, period)
    move = post_journal(db, 1, move_type, {
        "amount": amount,
        "date": close_dt,
        "source_model": move_type,
        "source_id": period_hash(period, tag),
        "account_period_id": source_period_id,
    })
    assert move.account_period_id == source_period_id
    db.commit()
    return move


def _period_bounds(period):
    """(该月最后一天 date, 月末 datetime) —— 与 parse_period 的月末语义一致。"""
    end_date = period_end_date(period)
    return end_date, datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59)


def _calc(db, period):
    return IncomeTaxEngine(db).calculate(1, period)


def _same_type_move_count(db, period, reverse):
    """属期窗口内同方向（计提/冲回）已入账凭证数——引擎幂等键序列号口径。

    与 TaxAccrualEngine._current_year_income_source_id 的统计同构
    （含历史人工/级联修正入账的同类型凭证）。断言点必须在差额凭证入账前取数。
    """
    source_type = (EntityType.TAX_INCOME_REVERSAL.value if reverse
                   else EntityType.TAX_INCOME.value)
    end_date, close_dt = _period_bounds(period)
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == _ledger(db).id,
        AccountMove.source_type == source_type,
        AccountMove.date_l1 >= datetime(end_date.year, end_date.month, 1).date(),
        AccountMove.date_l1 <= close_dt,
    ).count()


def _expected_income_source_id(period, reverse, target, amount, sequence):
    """引擎后缀幂等键（与 _current_year_income_source_id 组成同构）。"""
    suffix = (f"{Decimal(target).quantize(Q2, rounding=ROUND_HALF_UP)}:"
              f"{Decimal(amount).quantize(Q2, rounding=ROUND_HALF_UP)}:{sequence}")
    tag = f"income_rev:{suffix}" if reverse else f"income:{suffix}"
    return period_hash(period, tag)


def _engine_voucher(db, period, reverse, target, amount, sequence_before):
    """按期望幂等键取引擎差额凭证（正差额补提 / 负差额冲回）。"""
    sid = _expected_income_source_id(period, reverse, target, amount, sequence_before)
    source_type = (EntityType.TAX_INCOME_REVERSAL.value if reverse
                   else EntityType.TAX_INCOME.value)
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == _ledger(db).id,
        AccountMove.source_type == source_type,
        AccountMove.source_id == sid,
        AccountMove.is_reversal == False,  # noqa: E712
    ).one_or_none()


def _reopen(db, client, period, reason):
    """Explicit user-approved reopen of the actual historical period."""
    db.rollback()
    result = _post(client, "/api/finance/month-close/reopen", {
        "period": period, "reason": reason,
    })
    db.expire_all()
    return result


def _close(db, client, period, force, *, filed_reopen=False, expected_error=None):
    """Exercise the actual authenticated HTTP command and live original review.
    Reopen a filed month only when explicitly requested by the test, after
    proving that automatic force is refused and leaves all vouchers unchanged.
    """
    assert not (db.new or db.dirty or db.deleted)
    db.rollback()
    review = _month_preview(client, period)["force_review"] if force else None
    if filed_reopen:
        assert force and review["reason_code"] == "filed_history"
        before = db.query(AccountMove).count()
        refused = _post_close(client, period=period, force=True, force_review=review)
        assert refused.status_code == 422, refused.text
        error = refused.json()["error"]
        assert error["code"] == ErrorCode.VALIDATION_ERROR.value
        assert error["data"]["force_review"]["reason_code"] == "filed_history"
        assert db.query(AccountMove).count() == before
        reopened = _reopen(db, client, period, "合成已申报期间用户明确反月结，核对原券并保留原申报事实")
        assert {row["original_id"] for row in reopened["reversed_vouchers"]} >= set(review["original_move_ids"])
        force, review = False, None
    response = _post_close(client, period=period, force=force, force_review=review)
    db.expire_all()
    if expected_error is not None:
        assert response.status_code in (409, 422), response.text
        assert response.json()["error"]["code"] == expected_error.value, response.text
        return response.json()
    assert response.status_code == 200, response.text
    return response.json()


def _line_net(db, code, start=None, end=None, exclude_source_types=()):
    """科目（精确码）在 [start, end] 的贷−借净额；可排除指定来源类型。

    与 IncomeTaxEngine 的已计提口径同构（窗口包含 + 排除 payment 来源、
    不过滤冲红标志），用于对引擎 delta 做独立复算。
    """
    query = (
        db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .join(AccountMove, AccountMoveLine.move_id == AccountMove.id)
        .filter(LedgerAccount.ledger_id == _ledger(db).id,
                LedgerAccount.code == code)
    )
    if start is not None:
        query = query.filter(AccountMove.date_l1 >= start)
    if end is not None:
        query = query.filter(AccountMove.date_l1 <= end)
    if exclude_source_types:
        query = query.filter(
            AccountMove.source_type.notin_(list(exclude_source_types)))
    total = Decimal("0")
    for debit, credit in query.all():
        total += Decimal(str(credit or 0)) - Decimal(str(debit or 0))
    return total


def _move_fingerprint(move):
    return (move.id, move.source_type, move.source_id,
            str(move.amount_total_l2), str(move.date_l1)[:10],
            move.state, bool(move.is_reversal))


def _tax_family_moves(db):
    return db.query(AccountMove).filter(
        AccountMove.source_type.in_(TAX_FAMILY_SOURCE_TYPES),
        AccountMove.is_reversal == False,  # noqa: E712
    ).all()


def _count_non_reversal(db, source_type):
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == _ledger(db).id,
        AccountMove.source_type == source_type,
        AccountMove.is_reversal == False,  # noqa: E712
    ).count()


# ─────────────────── 资格事实种值（factories 助手，事实世界） ───────────────────


def _seed_verified_facts(db):
    """种已核实资格事实（factories 助手；T2b 接线后资格以事实行为唯一真相源）。

    2025 annual 用 bigboss 认可的核实数值（1 人/0.18 万元/非限制/小微是）；
    2026 Q1/Q2 人数与小微勾选照票面（1 人/是），资产/行业取 fixture 测试值
    （1800 元/非限制）补齐到法定三项——真实 2026 核实依据（预缴表资产总额、
    行业判定）待 bigboss 从原表补齐后才能实际更正；资料缺项时 resolver 判
    PENDING、月结被拦，该行为本身是对的（待核拦截由
    TestPendingBlocksCorrection 单独覆盖）。
    """
    seed_qualification_fact(
        db, 1, caliber="annual", year=2025, quarter=None,
        employee_count=1, total_assets_yuan=1800,
        industry_restricted=False, small_micro_declared=True,
        source_file="2025年度企业所得税年度申报表", source_location="A000000 第3页",
        verify_status="qualified")
    for quarter in (1, 2):
        seed_qualification_fact(
            db, 1, caliber="prepayment", year=2026, quarter=quarter,
            employee_count=1, total_assets_yuan=1800,
            industry_restricted=False, small_micro_declared=True,
            source_file=f"2026年Q{quarter}季度预缴申报表", source_location="A200000 第1页",
            verify_status="qualified")
    db.expire_all()


class TestCrossYearCorrectionFlow:
    """票面场景完整链路：25% 待核时代（87/90/92 形状）→ 资格核实录入 →
    逐期按实际申报状态正式反月结/重算 → 幂等复跑 → 外部事实原样。"""

    STATE = {}

    def test_01_build_25pct_era_with_pending_qualification(self, db, client):
        """布置 25% 待核时代：三笔历史计提/冲回 + 各期月结 + 2025 年结。

        待核且已计提恰等 25% 参考值（delta==0）→ 月结放行（T1 闸门 delta==0
        放行语义），与模拟库"待核时按 25% 计提入账"的历史状态同形。
        """
        _make_pending_account(db)
        assert db.query(models_finance.EntityQualificationFact).count() == 0

        # ── 2025-12：利润 2000 → 25% 参考值（引擎算出）→ 历史计提（87 形状）──
        paid_advance = _post(client, "/api/personal-advances", {
            "advancer_name": "测试垫付人", "amount": "500.00", "advance_date": "2025-12-05",
            "debit_account_code": "6601", "description": "合成真实垫付办公费",
        })
        advance_id = get_entity_id(paid_advance)
        _seed_profit(db, client, datetime(2025, 12, 20), revenue="2500")
        r_pending = _calc(db, "2025-12")
        assert r_pending.profit_l2 == Decimal("2000.00")
        assert r_pending.qualification_status == "pending_review"  # 缺事实行 → 待核
        ref_2025 = r_pending.tax_payable_l2                      # 待核 25% 参考
        assert ref_2025 > 0
        seed_2025 = _seed_historical_tax_move(
            db, "2025-12", reverse=False, amount=ref_2025, tag="seed_v87")
        close_2025 = _close(db, client, "2025-12", force=False)
        assert close_2025["status"] == "ok"
        assert close_2025["income_tax_unconfirmed"] is True      # 待核回显
        assert _calc(db, "2025-12").delta_l2 == 0                # 已计提恰等参考值
        STATE = self.STATE
        STATE["era_ref_2025"] = ref_2025
        STATE["original_year_close_transferred"] = \
            close_2025["period_close"]["year_close"]["transferred"]

        # ── 2026-01：利润 5000 → 25% 参考值 → 历史计提（90 形状）──
        # The 2025 official source remains a separate actual filing snapshot;
        # the 87.76 payment below must be linked to this exact original version.
        source = _seed_income_tax_declaration(client, db, "2025", "87.84", declared_date="2026-01-15")
        sale_id = _seed_profit(db, client, datetime(2026, 1, 10), revenue="5000")
        bank_id, _ = api_create_bank_account(client, _headers(), name="测试银行")
        receipt_result = _post(client, "/api/receipts", {
            "sale_order_id": sale_id, "receipt_method": "company",
            "bank_account_id": bank_id, "amount": "5000.00",
            "receipt_date": "2026-01-10", "idempotency_key": uniq("CIT_RC"),
            "description": "合成实际收到货款",
        })
        receipt_id = get_entity_id(receipt_result)
        payment_result = _post(client, "/api/payments", {
            "payment_type": "tax", "related_entity_type": "tax_payable", "related_entity_id": 0,
            "amount": "87.76", "withholding_tax_amount": 0,
            "payment_method": "company", "bank_account_id": bank_id,
            "tax_type": "income_tax", "tax_period": "2025", "payment_date": "2026-01-15",
            "idempotency_key": uniq("CIT_PAY"), "description": "合成实际缴2025所得税",
        })
        payment_id = get_entity_id(payment_result)
        db.expire_all()
        assert db.get(models.Payment, payment_id).tax_declaration_id == source["declaration_id"]
        assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("4912.24")
        assert _calc(db, "2026-01").profit_l2 == Decimal("5000.00")
        ref_jan = _calc(db, "2026-01").tax_payable_l2
        assert ref_jan > ref_2025                                # 累计口径变大的正向计提
        seed_jan = _seed_historical_tax_move(
            db, "2026-01", reverse=False, amount=ref_jan, tag="seed_v90")
        close_jan = _close(db, client, "2026-01", force=False)
        assert close_jan["status"] == "ok"
        assert _calc(db, "2026-01").delta_l2 == 0
        STATE["era_ref_jan"] = ref_jan

        # ── 2026-02：成本 1000 → 累计利润 4000 → 参考值小于已计提 → 历史冲回（92 形状）──
        _seed_profit(db, client, datetime(2026, 2, 20), cost="1000")
        ref_feb = _calc(db, "2026-02").tax_payable_l2
        assert ref_feb < ref_jan                                 # 累计利润回落
        posted_before_feb = _calc(db, "2026-02").posted_l2
        seed_feb = _seed_historical_tax_move(
            db, "2026-02", reverse=True,
            amount=posted_before_feb - ref_feb, tag="seed_v92")
        close_feb = _close(db, client, "2026-02", force=False)
        assert close_feb["status"] == "ok"
        assert _calc(db, "2026-02").delta_l2 == 0                # 25% 时代自洽
        STATE["era_ref_feb"] = ref_feb

        # 历史凭证指纹（87/90/92 形状的三笔）——后续步骤断言原样保留
        STATE["seeded"] = {
            "2025-12": _move_fingerprint(seed_2025),
            "2026-01": _move_fingerprint(seed_jan),
            "2026-02": _move_fingerprint(seed_feb),
        }
        # 2025 年结已发生（4103→4104）
        assert _count_non_reversal(db, EntityType.YEAR_CLOSE.value) == 1
        assert _count_non_reversal(db, EntityType.PERIOD_CLOSE.value) >= 2  # 2025-12 与 2026 两期

        # ── External facts were posted by the genuine entry before
        # their respective month was closed. Read immutable IDs, not labels.
        declaration = db.get(models_finance.IncomeTaxDeclaration, source["declaration_id"])
        payment = db.get(models.Payment, payment_id)
        receipt = db.get(models.Receipt, receipt_id)
        advance = db.get(models.PersonalAdvance, advance_id)
        txn_out = db.get(models.BankTransaction, payment.bank_transaction_id)
        txn_in = db.get(models.BankTransaction, receipt.bank_transaction_id)
        payment_move = db.query(AccountMove).filter_by(
            ledger_id=_ledger(db).id, source_type=EntityType.PAYMENT.value,
            source_id=payment.id, is_reversal=False).one()
        STATE["txn_out_id"], STATE["txn_in_id"] = txn_out.id, txn_in.id
        assert declaration.id == payment.tax_declaration_id
        assert receipt.amount_l1 == Decimal("5000.00") and payment.amount_l1 == Decimal("87.76")
        assert advance.amount == Decimal("500.00")

        def _row_dict(row, fields):
            return {f: (str(getattr(row, f)) if getattr(row, f) is not None else None)
                    for f in fields}

        STATE["facts_snapshot"] = {
            "declaration": _row_dict(declaration, (
                "id", "period", "period_start", "period_end", "income_type",
                "tax_payable_l1", "actual_tax_payable_l1", "tax_supplement_l1",
                "is_current", "source_evidence")),
            "payment": _row_dict(payment, (
                "id", "payment_type", "source_type", "source_id", "amount_l1",
                "payment_method", "tax_type", "tax_period", "tax_declaration_id",
                "bank_account_id", "bank_transaction_id")),
            "advance": _row_dict(advance, (
                "id", "advance_no", "advancer_name", "amount_l1",
                "debit_account_code", "repayment_status", "paid_amount_l4")),
            "txn_out": _row_dict(txn_out, (
                "id", "transaction_type", "amount_l1", "reference_no",
                "flow_category_l2", "is_reversed")),
            "txn_in": _row_dict(txn_in, (
                "id", "transaction_type", "amount_l1", "reference_no",
                "flow_category_l2", "is_reversed")),
        }
        STATE["payment_voucher"] = _move_fingerprint(payment_move)
        db.expire_all()

        # 缴款借方不进已计提：布置缴款后 delta 仍为 0（#295 排除语义）
        assert _calc(db, "2026-01").delta_l2 == 0

    def test_02_correct_2025_12_after_qualification_verified(self, db, client):
        """资格核实录入后重跑 2025-12：delta 自动冲回、原凭证保留、年结重做。"""
        STATE = self.STATE
        # 事实世界种值（T2b 接线后资格以属期事实行为唯一真相源）
        _seed_verified_facts(db)

        # The old direct early reopen/force sequence left 2026 closed while
        # changing the year-end source feeding it. Both entries must now refuse
        # it atomically; explicit reverse-order reopening precedes correction.
        review = _month_preview(client, "2025-12")["force_review"]
        assert review["reason_code"] == "PERIOD_REOPEN_DEPENDENCY"
        assert {item["period"] for item in review["later_closed_dependencies"]} == {"2026-01", "2026-02"}
        db.rollback()
        before = _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
        refused_reopen = client.post("/api/finance/month-close/reopen", headers=_headers(), json={
            "period": "2025-12", "reason": "合成旧顺序：后期仍关，禁止直接重开"})
        assert refused_reopen.status_code == 409, refused_reopen.text
        assert refused_reopen.json()["error"]["code"] == "PERIOD_REOPEN_DEPENDENCY"
        db.rollback()
        assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before
        refused_force = _post_close(client, period="2025-12", force=True, force_review=review)
        assert refused_force.status_code == 409, refused_force.text
        assert refused_force.json()["error"]["code"] == "PERIOD_REOPEN_DEPENDENCY"
        db.rollback()
        assert _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens")) == before
        for dependent in ("2026-02", "2026-01"):
            opened = _reopen(db, client, dependent, "合成倒序解除前期更正的已关依赖")
            assert opened["status"] == "reopened" and opened["closed"] is False

        r_before = _calc(db, "2025-12")
        assert r_before.qualification_status == "qualified"      # 事实行齐备 → QUALIFIED
        assert r_before.delta_l2 < 0, "已核实资格目标低于 25% 已计提 → 冲回方向"
        target_2025 = r_before.tax_payable_l2
        assert target_2025 < STATE["era_ref_2025"]               # 更正方向：税额下降
        # 幂等键序列号必须在差额凭证入账前取数（入账后同向计数会 +1）
        seq_before = _same_type_move_count(db, "2025-12", reverse=True)

        result = _close(db, client, "2025-12", force=True, filed_reopen=True)
        assert result["status"] == "ok"
        assert result["is_prior_year"] is False                  # 月结显式传 False

        # 更正落地：引擎复算 delta 归零（已计提 == 引擎目标值）
        r_after = _calc(db, "2025-12")
        assert r_after.delta_l2 == 0
        assert r_after.posted_l2 == r_after.tax_payable_l2
        assert r_after.small_micro_unconfirmed is False

        # 引擎差额凭证：冲回方向 + 后缀幂等键 + 属期日期 + 可回查 source
        rev = _engine_voucher(db, "2025-12", reverse=True, target=target_2025,
                              amount=abs(r_before.delta_l2), sequence_before=seq_before)
        assert rev is not None
        assert str(rev.date_l1)[:10] == "2025-12-31"             # 记属期日期
        assert rev.source_type == EntityType.TAX_INCOME_REVERSAL.value
        assert rev.source_id is not None
        assert Decimal(str(rev.amount_total_l2)) == abs(r_before.delta_l2)  # 差额 = |目标−已计提|

        # 原凭证（87 形状）保留：指纹逐项一致
        move_2025 = db.query(AccountMove).filter(
            AccountMove.id == STATE["seeded"]["2025-12"][0]).one()
        assert _move_fingerprint(move_2025) == STATE["seeded"]["2025-12"]

        # 年结重做：冲红旧 year_close 后按更正后净利润重过（4103→4104）
        assert result["period_close"]["year_close"]["status"] == "ok"
        transferred = result["period_close"]["year_close"]["transferred"]
        assert transferred == result["period_close"]["net_profit"]
        assert transferred != STATE["original_year_close_transferred"]  # 确实重做
        assert transferred > STATE["original_year_close_transferred"]   # 税额下降 → 净利润上升
        # 3004 余额 == 更正后净利润（年结传递到位）
        assert _line_net(db, "4104", end=date(2025, 12, 31)) == Decimal(str(transferred))
        # 旧年结凭证被冲红（存在 is_reversal=True 的 year_close）；force 重做
        # 保留审计轨迹：原始凭证不删除，追加冲红 + 新凭证，非冲红年结因此有两张
        # （原始 + 重做），余额由借贷对冲保持正确
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == _ledger(db).id,
            AccountMove.source_type == EntityType.YEAR_CLOSE.value,
            AccountMove.is_reversal == True,  # noqa: E712
        ).count() >= 1
        assert _count_non_reversal(db, EntityType.YEAR_CLOSE.value) == 2
        latest_year_close = db.query(AccountMove).filter(
            AccountMove.ledger_id == _ledger(db).id,
            AccountMove.source_type == EntityType.YEAR_CLOSE.value,
            AccountMove.is_reversal == False,  # noqa: E712
        ).order_by(AccountMove.id.desc()).first()
        assert Decimal(str(latest_year_close.amount_total_l2)) == Decimal(str(transferred))
        # period_close 同样冲红重做
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == _ledger(db).id,
            AccountMove.source_type == EntityType.PERIOD_CLOSE.value,
            AccountMove.is_reversal == True,  # noqa: E712
        ).count() >= 1

        # 跨年补结不走 6901（月结传 is_prior_year=False）
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.TAX_INCOME_PRIOR_YEAR.value).count() == 0
        assert _line_net(db, "6901") == 0

    def test_03_correct_2026_periods_chronological(self, db, client):
        """按属期升序重跑 2026-01、2026-02：差额自动产出、记属期日期、跨年不污染。"""
        STATE = self.STATE

        # ── 2026-01：缴款借方不计入已计提（#295），差额独立复算对齐引擎 ──
        r_jan_before = _calc(db, "2026-01")
        assert r_jan_before.qualification_status == "qualified"  # 2026 Q1 事实行齐备
        assert r_jan_before.delta_l2 < 0
        target_jan = r_jan_before.tax_payable_l2
        posted_excl_payment = _line_net(
            db, "222105", start=date(2026, 1, 1), end=date(2026, 1, 31),
            exclude_source_types=(EntityType.PAYMENT.value,))
        assert r_jan_before.delta_l2 == target_jan - posted_excl_payment
        seq_jan_before = _same_type_move_count(db, "2026-01", reverse=True)

        result_jan = _close(db, client, "2026-01", force=False)
        assert result_jan["status"] == "ok"
        assert result_jan["is_prior_year"] is False
        r_jan_after = _calc(db, "2026-01")
        assert r_jan_after.delta_l2 == 0
        rev_jan = _engine_voucher(db, "2026-01", reverse=True, target=target_jan,
                                  amount=abs(r_jan_before.delta_l2),
                                  sequence_before=seq_jan_before)
        assert rev_jan is not None
        assert str(rev_jan.date_l1)[:10] == "2026-01-31"         # 次年补结记属期日期
        assert Decimal(str(rev_jan.amount_total_l2)) == abs(r_jan_before.delta_l2)

        # ── 2026-02：1 月更正后已计提净额低于目标 → 正差额补提（方向由引擎定）──
        r_feb_before = _calc(db, "2026-02")
        assert r_feb_before.delta_l2 > 0, "1 月冲回后累计已计提 < 目标 → 补提方向"
        seq_feb_before = _same_type_move_count(db, "2026-02", reverse=False)
        result_feb = _close(db, client, "2026-02", force=False)
        assert result_feb["status"] == "ok"
        r_feb_after = _calc(db, "2026-02")
        assert r_feb_after.delta_l2 == 0
        accr_feb = _engine_voucher(db, "2026-02", reverse=False,
                                   target=r_feb_before.tax_payable_l2,
                                   amount=r_feb_before.delta_l2,
                                   sequence_before=seq_feb_before)
        assert accr_feb is not None
        assert str(accr_feb.date_l1)[:10] == "2026-02-28"
        assert Decimal(str(accr_feb.amount_total_l2)) == r_feb_before.delta_l2

        # 最终态：两年各自的目标值由引擎给出，已计提净额全部对齐
        assert _calc(db, "2025-12").posted_l2 == _calc(db, "2025-12").tax_payable_l2
        assert _calc(db, "2026-02").posted_l2 == _calc(db, "2026-02").tax_payable_l2
        # 2025 更正不被 2026 重跑污染（跨年窗口隔离）
        assert _line_net(db, "222105", start=date(2025, 1, 1), end=date(2025, 12, 31)) \
            == _calc(db, "2025-12").tax_payable_l2

        # 损益结转传递：4103 余额 == 税后累计净利润（引擎口径：累计利润 − 更正后目标税额）
        r_feb = _calc(db, "2026-02")
        assert _line_net(db, "4103", end=date(2026, 2, 28)) \
            == r_feb.profit_l2 - r_feb.tax_payable_l2

        # 历史凭证（87/90/92 形状）仍然原样
        for period, fingerprint in STATE["seeded"].items():
            move = db.query(AccountMove).filter(
                AccountMove.id == fingerprint[0]).one()
            assert _move_fingerprint(move) == fingerprint, period

        # 全程无 6901（is_prior_year=False 贯穿）
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.TAX_INCOME_PRIOR_YEAR.value).count() == 0

    def test_04_rerun_force_is_idempotent(self, db, client):
        """回归 #6：正式反月结/force重复重算不叠加调整（计提族凭证集合与净额不变）。"""
        STATE = self.STATE
        tax_before = {m.id: _move_fingerprint(m) for m in _tax_family_moves(db)}
        net_2025_before = _line_net(db, "222105", start=date(2025, 1, 1),
                                    end=date(2025, 12, 31))
        net_2026_before = _line_net(db, "222105", start=date(2026, 1, 1),
                                    end=date(2026, 2, 28))
        retained_before = _line_net(db, "4104")

        for dependent in ("2026-02", "2026-01"):
            opened = _reopen(db, client, dependent, "合成重复更正先按倒序解除后期依赖")
            assert opened["status"] == "reopened" and opened["closed"] is False
        result = _close(db, client, "2025-12", force=True, filed_reopen=True)
        assert result["status"] == "ok"
        for period in ("2026-01", "2026-02"):
            result = _close(db, client, period, force=False)
            assert result["status"] == "ok"
            # As soon as this month is the latest closed one, the old explicit
            # force/idempotency check is legal and remains exercised.
            forced = _close(db, client, period, force=True)
            assert forced["status"] == "ok"

        # 计提族凭证集合逐一不变（无新增、无改写）
        tax_after = {m.id: _move_fingerprint(m) for m in _tax_family_moves(db)}
        assert tax_after == tax_before
        # 222105 净额与 3004 净额不变（delta==0 → 不再出凭证）
        assert _line_net(db, "222105", start=date(2025, 1, 1), end=date(2025, 12, 31)) \
            == net_2025_before
        assert _line_net(db, "222105", start=date(2026, 1, 1), end=date(2026, 2, 28)) \
            == net_2026_before
        assert _line_net(db, "4104") == retained_before
        # 审计轨迹口径：原始 + 2025-12 两次 force 重做各补一张冲红对，
        # 非冲红年结共 3 张，但余额不动（重跑只冲红重过同额，不叠加金额）
        assert _count_non_reversal(db, EntityType.YEAR_CLOSE.value) == 3
        for period in ("2025-12", "2026-01", "2026-02"):
            assert _calc(db, period).delta_l2 == 0

    def test_05_external_facts_untouched(self, db, client):
        """回归 #7：申报/实缴/垫付/银行流水事实在更正全程逐项原样。"""
        STATE = self.STATE
        db.expire_all()
        declaration = db.query(models_finance.IncomeTaxDeclaration).filter(
            models_finance.IncomeTaxDeclaration.period == "2025").one()
        payment = db.query(models.Payment).filter(
            models.Payment.payment_type == "tax").one()
        advance = db.query(models.PersonalAdvance).one()
        txn_out = db.get(models.BankTransaction, STATE["txn_out_id"])
        txn_in = db.get(models.BankTransaction, STATE["txn_in_id"])

        def _row_dict(row, fields):
            return {f: (str(getattr(row, f)) if getattr(row, f) is not None else None)
                    for f in fields}

        snap = STATE["facts_snapshot"]
        assert _row_dict(declaration, (
            "id", "period", "period_start", "period_end", "income_type",
            "tax_payable_l1", "actual_tax_payable_l1", "tax_supplement_l1",
                "is_current", "source_evidence")) == snap["declaration"]
        assert _row_dict(payment, (
            "id", "payment_type", "source_type", "source_id", "amount_l1",
            "payment_method", "tax_type", "tax_period", "tax_declaration_id",
            "bank_account_id", "bank_transaction_id")) == snap["payment"]
        assert _row_dict(advance, (
            "id", "advance_no", "advancer_name", "amount_l1",
            "debit_account_code", "repayment_status", "paid_amount_l4")) \
            == snap["advance"]
        assert _row_dict(txn_out, (
            "id", "transaction_type", "amount_l1", "reference_no",
            "flow_category_l2", "is_reversed")) == snap["txn_out"]
        assert _row_dict(txn_in, (
            "id", "transaction_type", "amount_l1", "reference_no",
            "flow_category_l2", "is_reversed")) == snap["txn_in"]

        # 实缴凭证本身不被更正触碰（缴款是现金结算事实，非计提）
        payment_move = db.query(AccountMove).filter(
            AccountMove.id == STATE["payment_voucher"][0]).one()
        assert _move_fingerprint(payment_move) == STATE["payment_voucher"]
        assert db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.PAYMENT.value).count() == 1
        # 申报快照与更正后计提是两个口径：不为匹配而调（票面不改清单）
        assert Decimal(snap["declaration"]["tax_payable_l1"]) \
            != _calc(db, "2025-12").tax_payable_l2


class TestPendingBlocksCorrection:
    """资格未核实（事实行存在但 pending_review）时 force 重跑被闸拦、无副作用。

    resolver 规则 4：任一行待核 → PENDING（不把未核实当符合）；
    TestCrossYearCorrectionFlow.test_01 已覆盖「无任何事实行」的清空形态，
    本类覆盖「行在但未核实」形态——两种待核形态都拦。
    """

    def test_pending_fact_row_blocks_force_rerun_without_side_effects(self, db, client):
        _make_pending_account(db)
        _seed_profit(db, client, datetime(2026, 4, 20), revenue="4000")
        # 事实行存在但核实状态为待核（factories 助手直插，数值齐全也不放行）
        seed_qualification_fact(
            db, 1, caliber="prepayment", year=2026, quarter=2,
            employee_count=1, total_assets_yuan=1800,
            industry_restricted=False, small_micro_declared=True,
            verify_status="pending_review")
        db.expire_all()
        assert _calc(db, "2026-04").qualification_status == "pending_review"

        # 场景自检：确实存在非零待核差额（否则拦截无意义）
        assert _calc(db, "2026-04").delta_l2 != 0

        moves_before = db.query(AccountMove).count()
        tax_before = {m.id for m in _tax_family_moves(db)}
        _close(db, client, "2026-04", force=False,
               expected_error=ErrorCode.INCOME_TAX_QUALIFICATION_PENDING)
        assert db.query(AccountMove).count() == moves_before
        assert {m.id for m in _tax_family_moves(db)} == tax_before
        assert _count_non_reversal(db, EntityType.PERIOD_CLOSE.value) == 0
        assert _count_non_reversal(db, EntityType.YEAR_CLOSE.value) == 0

        # A force request now requires a *real* closed original period. Close
        # under verified qualification, then make the current qualification
        # pending in the synthetic source history before a genuine force review.
        clear_qualification_facts(db)
        seed_qualification_fact(
            db, 1, caliber="prepayment", year=2026, quarter=2,
            employee_count=1, total_assets_yuan=1800,
            industry_restricted=False, small_micro_declared=True,
            verify_status="qualified")
        assert _close(db, client, "2026-04", force=False)["status"] == "ok"
        clear_qualification_facts(db)
        seed_qualification_fact(
            db, 1, caliber="prepayment", year=2026, quarter=2,
            employee_count=1, total_assets_yuan=1800,
            industry_restricted=False, small_micro_declared=True,
            verify_status="pending_review")
        assert _calc(db, "2026-04").qualification_status == "pending_review"
        assert _calc(db, "2026-04").delta_l2 != 0
        moves_before = db.query(AccountMove).count()
        tax_before = {m.id: _move_fingerprint(m) for m in _tax_family_moves(db)}
        close_before = _count_non_reversal(db, EntityType.PERIOD_CLOSE.value)
        year_before = _count_non_reversal(db, EntityType.YEAR_CLOSE.value)
        _close(db, client, "2026-04", force=True,
               expected_error=ErrorCode.INCOME_TAX_QUALIFICATION_PENDING)
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before
        assert {m.id: _move_fingerprint(m) for m in _tax_family_moves(db)} == tax_before
        assert _count_non_reversal(db, EntityType.PERIOD_CLOSE.value) == close_before
        assert _count_non_reversal(db, EntityType.YEAR_CLOSE.value) == year_before


class TestRepeatedCorrectionConvergence:
    """G-T4-1 修复后的三类更正场景（原 xfail 证据用例转正）：

    幂等键带「目标:差额:同向次数」后缀后——
    1. 同向二次更正：差额变化出新键入账，累计收敛到目标（修复前被固定键
       静默吞掉，已计提≠目标且无报错）；
    2. 反向更正：已关期间需先正式反月结再录真实新增业务，另一方向键空间独立；
    3. 重复执行：同状态 delta 归零不进计提分支，凭证集合不再增长。
    """

    def test_same_direction_opposite_and_repeat_corrections(self, db, client):
        _make_pending_account(db)
        _seed_profit(db, client, datetime(2026, 6, 20), revenue="4000")
        ref = _calc(db, "2026-06").tax_payable_l2
        _seed_historical_tax_move(db, "2026-06", reverse=False, amount=ref,
                                  tag="seed_v100")
        assert _close(db, client, "2026-06", force=False)["status"] == "ok"

        _seed_verified_facts(db)

        # 第一次更正（冲回方向）：键 = income_rev:目标:差额:0，正常落地
        r1 = _calc(db, "2026-06")
        assert r1.delta_l2 < 0
        seq1 = _same_type_move_count(db, "2026-06", reverse=True)
        assert _close(db, client, "2026-06", force=True)["status"] == "ok"
        rev1 = _engine_voucher(db, "2026-06", reverse=True, target=r1.tax_payable_l2,
                               amount=abs(r1.delta_l2), sequence_before=seq1)
        assert rev1 is not None
        assert _calc(db, "2026-06").delta_l2 == 0

        # 反向更正（利润升 → 补提方向）：独立键空间，正常入账
        _reopen(db, client, "2026-06", "合成核实漏记的实际服务收入")
        _seed_profit(db, client, datetime(2026, 6, 22), revenue="2000")
        r2 = _calc(db, "2026-06")
        assert r2.delta_l2 > 0
        seq2 = _same_type_move_count(db, "2026-06", reverse=False)
        assert _close(db, client, "2026-06", force=False)["status"] == "ok"
        accr2 = _engine_voucher(db, "2026-06", reverse=False, target=r2.tax_payable_l2,
                                amount=r2.delta_l2, sequence_before=seq2)
        assert accr2 is not None
        assert _calc(db, "2026-06").delta_l2 == 0

        # 第二次同向更正（利润再降 → 又是冲回方向）：序列号递增出新键，不再被吞
        _reopen(db, client, "2026-06", "合成核实漏记的实际管理费用")
        _seed_profit(db, client, datetime(2026, 6, 25), cost="3000")
        r3 = _calc(db, "2026-06")
        assert r3.delta_l2 < 0
        seq3 = _same_type_move_count(db, "2026-06", reverse=True)
        assert seq3 == seq1 + 1, "第一次更正的冲回凭证计入同向次数"
        assert _close(db, client, "2026-06", force=False)["status"] == "ok"
        rev3 = _engine_voucher(db, "2026-06", reverse=True, target=r3.tax_payable_l2,
                               amount=abs(r3.delta_l2), sequence_before=seq3)
        assert rev3 is not None, "第二次同向更正必须出新差额凭证（G-T4-1 修复点）"
        assert rev3.source_id != rev1.source_id, "同向两次更正的幂等键必须不同"
        assert Decimal(str(rev3.amount_total_l2)) == abs(r3.delta_l2)
        assert _calc(db, "2026-06").delta_l2 == 0

        # 重复执行（无进一步利润变动）：delta 归零不进计提分支，凭证不再增长
        tax_before = {m.id for m in _tax_family_moves(db)}
        assert _close(db, client, "2026-06", force=True)["status"] == "ok"
        assert _calc(db, "2026-06").delta_l2 == 0
        assert {m.id for m in _tax_family_moves(db)} == tax_before

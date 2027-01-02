"""变换不变性（metamorphic）用例：红冲之后库存与账面余额必须回到原值。

性质取「正向 → 红冲 = 恒等」这条不变量，用普通参数化用例覆盖（状态机式随机游走
属阶段 5，尚未接入），并把它钉在收编后的取数口径上：库存读引擎列 total_value_l4，
余额读 LedgerAccountBalance。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from engine_inventory import InventoryEngine
from commands.base import dispatch
from commands.finance_commands import ReverseJournal
from commands.tax_declaration_commands import DeclareSurcharge, DeclareVAT
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id, reverse_journal
from models import AuditLog, Inventory, OperationLog
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount,
    LedgerAccountBalance, SurchargeDeclaration, VATDeclaration,
)
from tests.factories import ensure_default_account, make_product
from utils.period import period_hash

# 含除法不整除的组合：红冲后必须逐分回到原值，不能留下 6 位精度的残渣
REVERSAL_GRID = [
    (3, Decimal("10")),
    (7, Decimal("3.33")),
    (12, Decimal("0.07")),
    (1, Decimal("999999.99")),
    (6, Decimal("33.3333")),
]

SURCHARGE_GRID = [
    (Decimal("7.00"), Decimal("3.00"), Decimal("2.00")),
    (Decimal("3.50"), Decimal("1.50"), Decimal("1.00")),
    (Decimal("0.01"), Decimal("0.02"), Decimal("0.03")),
    # 大额档：原来单独成一条用例（缺 posted != before 前置断言），并入网格后一并补上
    (Decimal("700.00"), Decimal("300.00"), Decimal("200.00")),
]


def _snapshot_of(db, account_id, codes):
    """科目余额读数：{科目编码: 带号余额}。"""
    rows = (
        db.query(LedgerAccount.code, LedgerAccountBalance.balance_l4)
        .join(LedgerAccountBalance, LedgerAccountBalance.ledger_account_id == LedgerAccount.id)
        .filter(LedgerAccount.ledger_id == get_existing_ledger_id(db, account_id),
                LedgerAccount.code.in_(codes))
        .all()
    )
    return {code: Decimal(str(balance)) for code, balance in rows}


def _tax_physical_snapshot(db):
    """比较真实申报、凭证、核销、余额及审计行，不以出参或行数代替事实。"""
    db.expire_all()
    models = (VATDeclaration, SurchargeDeclaration, AccountMove,
              AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance,
              OperationLog, AuditLog)
    return tuple(tuple(tuple(row) for row in db.execute(
        model.__table__.select().order_by(*model.__table__.primary_key.columns)
    )) for model in models)


class TestInventoryReversalMetamorphic:
    """库存：正向流水红冲后数量与账面价值回到原值。"""

    @pytest.mark.parametrize("quantity,unit_cost", REVERSAL_GRID)
    def test_inbound_then_reverse_returns_to_empty(self, db, quantity, unit_cost):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, quantity, unit_cost, "purchase_order", 900,
                       operator="fixture-stock", move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        assert inv.quantity_l4 == quantity
        assert inv.total_value_l4 == (quantity * unit_cost).quantize(Decimal("0.01"))

        engine.reverse(1, product.id, quantity, unit_cost, "purchase_order", 900,
                       operator="fixture-stock", move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        assert inv.quantity_l4 == 0
        assert inv.total_value_l4 == Decimal("0.00")
        # 库存总额的唯一真相源是引擎列；红冲后现算口径（单价×数量）也必须同为 0
        assert inv.average_cost_l4 == Decimal("0")

    def test_outbound_then_reverse_returns_original_value(self, db):
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, 10, Decimal("12.345678"), "purchase_order", 901,
                       operator="fixture-stock", move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        before_qty, before_value = inv.quantity_l4, inv.total_value_l4

        engine.outbound(1, product.id, 3, "sale_order", 902,
                        operator="fixture-stock", move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        assert inv.quantity_l4 == before_qty - 3

        engine.reverse(1, product.id, 3, Decimal("12.345678"), "sale_order", 902,
                       operator="fixture-stock", move_date=datetime(2026, 6, 3))
        db.refresh(inv)
        assert (inv.quantity_l4, inv.total_value_l4) == (before_qty, before_value)

    def test_repeated_reversal_is_idempotent(self, db):
        """同一原单第二次红冲不再改数：幂等键挡住后库存仍停在原值。"""
        ensure_default_account(db, account_id=1)
        product = make_product(db, account_id=1)
        engine = InventoryEngine(db)

        engine.inbound(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       operator="fixture-stock", move_date=datetime(2026, 6, 1))
        inv = db.query(Inventory).filter(Inventory.product_id == product.id).one()
        engine.reverse(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       operator="fixture-stock", move_date=datetime(2026, 6, 2))
        db.refresh(inv)
        after_first = (inv.quantity_l4, inv.total_value_l4)

        engine.reverse(1, product.id, 5, Decimal("20"), "purchase_order", 903,
                       operator="fixture-stock", move_date=datetime(2026, 6, 3))
        db.refresh(inv)
        assert (inv.quantity_l4, inv.total_value_l4) == after_first


class TestJournalBalanceReversalMetamorphic:
    """账面余额：计提分录冲红后各科目带号余额回到原值。"""

    @pytest.mark.parametrize("urban,education,local", SURCHARGE_GRID)
    def test_post_then_reverse_returns_balances(self, signed_db, urban, education, local):
        from account_codes import (
            TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
            TAX_SURCHARGE_LOCAL_EDUCATION,
            CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE,
            LOCAL_EDUCATION_SURCHARGE_PAYABLE,
        )
        db = signed_db
        expenses = (TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION,
                    TAX_SURCHARGE_LOCAL_EDUCATION)
        payables = (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE,
                    LOCAL_EDUCATION_SURCHARGE_PAYABLE)
        codes = expenses + payables
        amounts = (urban, education, local)
        zero = Decimal("0.00")
        day = date(2026, 6, 30)
        period = "2026-Q2"
        scope = {"account_id": 1, "operator": "signed-test", "period": period}
        ledger_id = get_existing_ledger_id(db, 1)
        before = _snapshot_of(db, 1, codes)
        assert set(before) == set(codes)

        # 网格是合成申报回执的实际分项输入，不是由 VAT 估算税率碰凑出的金额。
        # 小规模 VAT 申报只记录实际回执，不另行影响附加税费用或负债余额。
        vat = dispatch(DeclareVAT(**scope, taxpayer_type="small_scale",
            declared_vat_l1=Decimal("10000"), declared_at=datetime(2026, 7, 15),
            source_evidence="合成VAT原申报回执 VAT-001"), db)
        first = dispatch(DeclareSurcharge(**scope, vat_declaration_id=vat["id"],
            urban_construction_tax_l1=urban, education_surcharge_l1=education,
            local_education_surcharge_l1=local, declared_at=datetime(2026, 7, 15),
            source_evidence="合成附加税原申报回执 SUR-001"), db)
        old = db.query(SurchargeDeclaration).filter_by(
            account_id=1, period=period, id=first["id"], is_current=True).one()
        assert (old.urban_construction_tax_l1, old.education_surcharge_l1,
                old.local_education_surcharge_l1) == amounts
        assert old.vat_declaration_id == vat["id"] and old.total_l1 == sum(amounts)
        assert old.verification_status == "verified"

        moves = db.query(AccountMove).filter_by(
            ledger_id=ledger_id, source_type="tax_surcharge",
            source_id=period_hash(period, "surcharge"))
        original = moves.one()
        assert original.state == "posted" and not original.is_reversal
        assert original.tax_declaration_id == old.id and original.date_l1 == day
        assert original.amount_total_l2 == sum(amounts)
        posted = _snapshot_of(db, 1, codes)
        assert posted != before, "计提未改变余额，用例没有真正过账"
        assert posted == {
            **{code: before[code] + amount for code, amount in zip(expenses, amounts)},
            **{code: before[code] - amount for code, amount in zip(payables, amounts)},
        }

        # 对确实已经过账的原券，旧通用入口缺更正版本必须拒绝，即使 force=True。
        before_forbidden = _tax_physical_snapshot(db)
        with pytest.raises(BusinessError) as rejected:
            reverse_journal(db, 1, "tax_surcharge", original.source_id)
        assert rejected.value.code == ErrorCode.RULE_VIOLATION
        assert "明确更正版本" in rejected.value.data["details"]
        assert _tax_physical_snapshot(db) == before_forbidden
        with pytest.raises(BusinessError) as forced:
            reverse_journal(db, 1, "tax_surcharge", original.source_id,
                            force=True, exact_original_move_id=original.id)
        assert forced.value.code == ErrorCode.RULE_VIOLATION
        assert "明确更正版本" in forced.value.data["details"]
        assert _tax_physical_snapshot(db) == before_forbidden
        with pytest.raises(BusinessError) as command_rejected:
            dispatch(ReverseJournal(account_id=1, operator="signed-test",
                source_type="tax_surcharge", source_id=original.source_id), db)
        assert command_rejected.value.code == ErrorCode.JOURNAL_REVERSAL_INVALID
        assert _tax_physical_snapshot(db) == before_forbidden
        assert _snapshot_of(db, 1, codes) == posted

        # 正式更正外部申报为零，必须保留原 VAT/附加税版本与原券历史。
        corrected_vat = dispatch(DeclareVAT(**scope, taxpayer_type="small_scale",
            declared_vat_l1=zero, declared_at=datetime(2026, 7, 16), force=True,
            expected_current_id=vat["id"], revision_reason="合成原VAT回执正式更正为零",
            source_evidence="合成VAT更正回执 VAT-002"), db)
        correction = DeclareSurcharge(**scope, vat_declaration_id=corrected_vat["id"],
            urban_construction_tax_l1=zero, education_surcharge_l1=zero,
            local_education_surcharge_l1=zero, expected_current_id=old.id,
            declared_at=datetime(2026, 7, 16), revision_reason="合成原附加税回执正式更正为零",
            source_evidence="合成附加税更正回执 SUR-002")
        corrected = dispatch(correction, db)
        db.expire_all()
        new = db.query(SurchargeDeclaration).filter_by(
            account_id=1, period=period, id=corrected["id"], is_current=True).one()
        assert new.supersedes_id == old.id and not old.is_current
        assert new.vat_declaration_id == corrected_vat["id"]
        assert new.vat_payable_l1 == zero
        assert (new.urban_construction_tax_l1, new.education_surcharge_l1,
                new.local_education_surcharge_l1, new.total_l1) == (zero,) * 4
        assert (old.urban_construction_tax_l1, old.education_surcharge_l1,
                old.local_education_surcharge_l1) == amounts
        assert old.vat_declaration_id == vat["id"]
        assert old.source_evidence == "合成附加税原申报回执 SUR-001"
        assert db.query(SurchargeDeclaration).filter_by(account_id=1, period=period).count() == 2

        # 同一原券恰好一张借贷镜像；零更正不再创建第二张正向凭证。
        assert moves.count() == 2
        reversal = moves.filter_by(is_reversal=True).one()
        assert reversal.reversed_entry_id == original.id
        assert reversal.tax_declaration_id == new.id and reversal.state == "posted"
        assert reversal.date_l1 == original.date_l1 == day
        assert reversal.amount_total_l2 == original.amount_total_l2 == sum(amounts)
        original_lines = {line.ledger_account_id: (line.debit_l2, line.credit_l2)
                          for line in original.line_ids}
        reversed_lines = {line.ledger_account_id: (line.debit_l2, line.credit_l2)
                          for line in reversal.line_ids}
        assert len(original.line_ids) == len(reversal.line_ids) == len(codes)
        assert len(original_lines) == len(reversed_lines) == len(codes)
        assert reversed_lines == {key: (credit, debit)
                                  for key, (debit, credit) in original_lines.items()}
        assert _snapshot_of(db, 1, codes) == before

        # 同一更正重放只能返回实际既有版本，不再改变任一业务事实。
        after_first = _tax_physical_snapshot(db)
        replay = dispatch(correction, db)
        assert replay["replayed"] is True and replay["id"] == new.id
        assert _tax_physical_snapshot(db) == after_first
        assert _snapshot_of(db, 1, codes) == before

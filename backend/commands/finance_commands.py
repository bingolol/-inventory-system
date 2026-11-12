"""财务 Command + Handler — 3个命令覆盖期初余额+现金流水业务操作

从 routers/opening_balances.py + routers/cash_flows.py 逻辑提取，Command 模式封装。
每个 Handler 包含：数据校验 → ORM 操作 → 日志记录。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models

from .base import Command, CommandHandler, register
from crud.base import log_op
import errors
from errors import BusinessError, ErrorCode
from enums import derive_flow_category, flow_business_kind_for_counter_account
from lineage import writes
from utils import to_decimal
from utils.price import ROUND_HALF_UP
from account_codes import CHART_OF_ACCOUNTS, account_code_exists, ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, ACCUMULATED_AMORTIZATION, ACCUMULATED_DEPRECIATION, ASSET_DISPOSAL_GAINS, BANK_DEPOSITS, CASH_ON_HAND, FIXED_ASSETS, INTANGIBLE_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS, MAIN_BUSINESS_INCOME, PAID_IN_CAPITAL, PROFIT_DISTRIBUTION, SELLING_EXPENSES, SHORT_TERM_LOANS, TAXES_PAYABLE
from reports.definitions.balance_sheet import TAX_PAYABLE_FIELD
from operation_result import EntityType
from models import BankAccount, CashFlowTransaction, OpeningBalance


# ═══════════════════════════════════════════════════════════
# 1. CreateOpeningBalance — 创建期初余额
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateOpeningBalance(Command):
    date: str = ""                          # YYYY-MM-DD
    cash_balance: Any = None                # Decimal
    bank_balance: Any = None                # Decimal
    accounts_receivable: Any = None         # Decimal
    inventory_value: Any = None             # Decimal
    fixed_assets_original: Any = None       # Decimal (非流动资产)
    accumulated_depreciation: Any = None    # Decimal (累计折旧)
    intangible_assets_original: Any = None  # Decimal (无形资产原值)
    accumulated_amortization: Any = None    # Decimal (累计摊销)
    accounts_payable: Any = None            # Decimal
    tax_payable: Any = None                 # Decimal
    long_term_borrowings: Any = None        # Decimal (非流动负债)
    paid_in_capital: Any = None             # Decimal
    retained_earnings: Any = None           # Decimal
    force: bool = False                     # 用户已确认新期初遮蔽原期初


@register(CreateOpeningBalance)
class CreateOpeningBalanceHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    @writes(OpeningBalance.date_l1)
    @writes(OpeningBalance.cash_balance_l1)
    @writes(OpeningBalance.bank_balance_l1)
    @writes(OpeningBalance.accounts_receivable_l1)
    @writes(OpeningBalance.inventory_value_l1)
    @writes(OpeningBalance.fixed_assets_original_l1)
    @writes(OpeningBalance.accumulated_depreciation_l1)
    @writes(OpeningBalance.intangible_assets_original_l1)
    @writes(OpeningBalance.accumulated_amortization_l1)
    @writes(OpeningBalance.accounts_payable_l1)
    @writes(OpeningBalance.tax_payable_l1)
    @writes(OpeningBalance.long_term_borrowings_l1)
    @writes(OpeningBalance.paid_in_capital_l1)
    @writes(OpeningBalance.retained_earnings_l1)
    def handle(self, cmd: CreateOpeningBalance, db: Any) -> Any:
        # 1. 校验：日期不能重复
        ob_date = datetime.strptime(cmd.date, "%Y-%m-%d").date()
        existing = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.account_id == cmd.account_id,
            models.OpeningBalance.date_l1 == ob_date,
            models.OpeningBalance.is_reversed == False,
        ).first()
        if existing:
            raise BusinessError(code=ErrorCode.BALANCE_ALREADY_EXISTS, data={"date": cmd.date})

        # 1.5 门禁分两档，各自独立判定，都要显式确认才落库：
        # 档1 遮蔽原期初（与有没有业务凭证无关）；档2 无原期初但已有过账业务凭证
        from services.opening_balance_lock import (
            opening_balance_shadow_problem, posted_business_move_count, shadowable_opening_balance,
        )
        problem = opening_balance_shadow_problem(db, cmd.account_id, ob_date)
        if problem is not None and not cmd.force:
            raise BusinessError(code=problem.code, data=problem.data)
        shadowed_ob = shadowable_opening_balance(db, cmd.account_id, ob_date)
        business_moves = posted_business_move_count(db, cmd.account_id)

        # 2. 校验：资产 = 负债 + 权益（含非流动资产/负债）
        total_assets = (to_decimal(cmd.cash_balance) + to_decimal(cmd.bank_balance)
                        + to_decimal(cmd.accounts_receivable) + to_decimal(cmd.inventory_value)
                        + to_decimal(cmd.fixed_assets_original) - to_decimal(cmd.accumulated_depreciation)
                        + to_decimal(cmd.intangible_assets_original) - to_decimal(cmd.accumulated_amortization))
        total_liabilities = to_decimal(cmd.accounts_payable) + to_decimal(cmd.tax_payable) + to_decimal(cmd.long_term_borrowings)
        total_equity = to_decimal(cmd.paid_in_capital) + to_decimal(cmd.retained_earnings)
        if total_assets != total_liabilities + total_equity:
            raise BusinessError(
                code=ErrorCode.BALANCE_SHEET_UNBALANCED,
                data={"assets": total_assets, "liabilities": total_liabilities + total_equity}
            )

        # 3. 创建 ORM 对象
        opening_balance = models.OpeningBalance(
            account_id=cmd.account_id,
            date_l1=ob_date,
            cash_balance_l1=cmd.cash_balance,
            bank_balance_l1=cmd.bank_balance,
            accounts_receivable_l1=cmd.accounts_receivable,
            inventory_value_l1=cmd.inventory_value,
            fixed_assets_original_l1=cmd.fixed_assets_original,
            accumulated_depreciation_l1=cmd.accumulated_depreciation,
            intangible_assets_original_l1=cmd.intangible_assets_original,
            accumulated_amortization_l1=cmd.accumulated_amortization,
            accounts_payable_l1=cmd.accounts_payable,
            tax_payable_l1=cmd.tax_payable,
            long_term_borrowings_l1=cmd.long_term_borrowings,
            paid_in_capital_l1=cmd.paid_in_capital,
            retained_earnings_l1=cmd.retained_earnings,
        )
        db.add(opening_balance)
        db.flush()

        # 4. 过账到总账
        lines = []
        for code, field in [(CASH_ON_HAND, "cash_balance"), (BANK_DEPOSITS, "bank_balance"),
                            (ACCOUNTS_RECEIVABLE, "accounts_receivable"), (INVENTORY_GOODS, "inventory_value"),
                            (FIXED_ASSETS, "fixed_assets_original"), (INTANGIBLE_ASSETS, "intangible_assets_original")]:
            val = to_decimal(getattr(cmd, field, 0))
            if val > 0:
                lines.append({"account_code": code, "debit": val, "credit": Decimal("0")})
        for code, field in [(ACCUMULATED_DEPRECIATION, "accumulated_depreciation"), (ACCUMULATED_AMORTIZATION, "accumulated_amortization"),
                            (ACCOUNTS_PAYABLE, "accounts_payable"), (TAXES_PAYABLE, TAX_PAYABLE_FIELD),
                            (LONG_TERM_LOANS, "long_term_borrowings"), (PAID_IN_CAPITAL, "paid_in_capital"),
                            (PROFIT_DISTRIBUTION, "retained_earnings")]:
            val = to_decimal(getattr(cmd, field, 0))
            if val > 0:
                lines.append({"account_code": code, "debit": Decimal("0"), "credit": val})
        from finance_integration import post_journal
        post_journal(db, cmd.account_id, EntityType.OPENING_BALANCE.value, {
            "lines": lines,
            "date": cmd.date,
            "source_model": EntityType.OPENING_BALANCE.value,
            "source_id": opening_balance.id,
        })

        # 5. 同步 BankAccount.balance 与 1002 科目余额
        #    防止期初余额进总账但 BankAccount.balance 未更新导致后续付款/收款校验出错
        #    若账本下有多个 BankAccount，按"第一个"作为主账户累计（与日常付款/收款用 BankAccount 一致）
        bank_balance_val = to_decimal(cmd.bank_balance)
        if bank_balance_val > 0:
            bank_account = db.query(models.BankAccount).filter(
                models.BankAccount.account_id == cmd.account_id,
            ).order_by(models.BankAccount.id.asc()).first()
            if bank_account:
                bank_account.balance_l4 = (to_decimal(bank_account.balance_l4) + bank_balance_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            else:
                # 没有银行账户时记录日志（不影响期初余额过账本身）
                import logging
                logging.getLogger("inventory").warning(
                    "[OpeningBalance] 账本 %s 期初银行余额 %s 但无关联 BankAccount，"
                    "请后续手动创建 BankAccount 后通过启动同步对齐",
                    cmd.account_id, bank_balance_val,
                )

        # 5. 日志（带确认的问题要留下审计：前后值、影响范围、操作人）
        summary = f"创建期初余额: {cmd.date}"
        if problem is not None:
            impacts = []
            if shadowed_ob is not None:
                impacts.append(
                    f"遮蔽原期初 #{shadowed_ob.id} {shadowed_ob.date_l1}"
                    f"（银行期初 {shadowed_ob.bank_balance_l1} → {opening_balance.bank_balance_l1}，"
                    f"现金期初 {shadowed_ob.cash_balance_l1} → {opening_balance.cash_balance_l1}）")
            if business_moves:
                impacts.append(f"账套 {business_moves} 张已过账业务凭证仍按原口径挂账")
            summary += "（确认" + "；".join(impacts) + "）"
        log_op(db, cmd.account_id, "create", EntityType.OPENING_BALANCE.value, opening_balance.id,
             summary, operator=cmd.operator)
        db.flush()
        return opening_balance


# ═══════════════════════════════════════════════════════════
# 2. UpdateOpeningBalance — 更新期初余额
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateOpeningBalance(Command):
    opening_balance_id: int = 0
    date: Optional[str] = None              # YYYY-MM-DD
    cash_balance: Any = None                # Optional[Decimal]
    bank_balance: Any = None                # Optional[Decimal]
    accounts_receivable: Any = None         # Optional[Decimal]
    inventory_value: Any = None             # Optional[Decimal]
    fixed_assets_original: Any = None       # Optional[Decimal]
    accumulated_depreciation: Any = None    # Optional[Decimal]
    intangible_assets_original: Any = None  # Optional[Decimal]
    accumulated_amortization: Any = None    # Optional[Decimal]
    accounts_payable: Any = None            # Optional[Decimal]
    tax_payable: Any = None                 # Optional[Decimal]
    long_term_borrowings: Any = None        # Optional[Decimal]
    paid_in_capital: Any = None             # Optional[Decimal]
    retained_earnings: Any = None           # Optional[Decimal]


@register(UpdateOpeningBalance)
class UpdateOpeningBalanceHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    @writes(OpeningBalance.date_l1)
    @writes(OpeningBalance.cash_balance_l1)
    @writes(OpeningBalance.bank_balance_l1)
    @writes(OpeningBalance.accounts_receivable_l1)
    @writes(OpeningBalance.inventory_value_l1)
    @writes(OpeningBalance.fixed_assets_original_l1)
    @writes(OpeningBalance.accumulated_depreciation_l1)
    @writes(OpeningBalance.intangible_assets_original_l1)
    @writes(OpeningBalance.accumulated_amortization_l1)
    @writes(OpeningBalance.accounts_payable_l1)
    @writes(OpeningBalance.tax_payable_l1)
    @writes(OpeningBalance.long_term_borrowings_l1)
    @writes(OpeningBalance.paid_in_capital_l1)
    @writes(OpeningBalance.retained_earnings_l1)
    def handle(self, cmd: UpdateOpeningBalance, db: Any) -> Any:
        # 1. 查旧记录
        old_ob = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.id == cmd.opening_balance_id,
            models.OpeningBalance.account_id == cmd.account_id,
            models.OpeningBalance.is_reversed == False,
        ).first()
        if not old_ob:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "期初余额", "order_id": cmd.opening_balance_id})

        # 1.5 门禁：账套已有业务凭证时禁止重算期初
        from services.opening_balance_lock import assert_no_posted_business
        assert_no_posted_business(db, cmd.account_id, "修改")

        # 2. 用旧值兜底，组装新值
        def _new(old_val, cmd_val):
            return cmd_val if cmd_val is not None else old_val

        new_date = _new(old_ob.date_l1.isoformat(), cmd.date)
        new_cash = _new(old_ob.cash_balance_l1, cmd.cash_balance)
        new_bank = _new(old_ob.bank_balance_l1, cmd.bank_balance)
        new_ar = _new(old_ob.accounts_receivable_l1, cmd.accounts_receivable)
        new_inv = _new(old_ob.inventory_value_l1, cmd.inventory_value)
        new_fa = _new(old_ob.fixed_assets_original_l1, cmd.fixed_assets_original)
        new_dep = _new(old_ob.accumulated_depreciation_l1, cmd.accumulated_depreciation)
        new_ia = _new(old_ob.intangible_assets_original_l1, cmd.intangible_assets_original)
        new_amort = _new(old_ob.accumulated_amortization_l1, cmd.accumulated_amortization)
        new_ap = _new(old_ob.accounts_payable_l1, cmd.accounts_payable)
        new_tax = _new(old_ob.tax_payable_l1, cmd.tax_payable)
        new_ltb = _new(old_ob.long_term_borrowings_l1, cmd.long_term_borrowings)
        new_pic = _new(old_ob.paid_in_capital_l1, cmd.paid_in_capital)
        new_re = _new(old_ob.retained_earnings_l1, cmd.retained_earnings)

        # 3. 校验：资产 = 负债 + 权益
        total_assets = (to_decimal(new_cash) + to_decimal(new_bank) + to_decimal(new_ar) + to_decimal(new_inv)
                        + to_decimal(new_fa) - to_decimal(new_dep) + to_decimal(new_ia) - to_decimal(new_amort))
        total_liabilities = to_decimal(new_ap) + to_decimal(new_tax) + to_decimal(new_ltb)
        total_equity = to_decimal(new_pic) + to_decimal(new_re)
        if total_assets != total_liabilities + total_equity:
            raise BusinessError(
                code=ErrorCode.BALANCE_SHEET_UNBALANCED,
                data={"assets": total_assets, "liabilities": total_liabilities + total_equity}
            )

        # 4. 冲红旧凭证（force=True 允许同一 source_id 反复更新后重建）
        from finance_integration import reverse_journal
        reverse_journal(db, cmd.account_id, EntityType.OPENING_BALANCE.value, old_ob.id, force=True)

        # 5. 标记旧记录作废（先落库，部分唯一索引才允许同日新记录插入）
        old_ob.is_reversed = True
        db.flush()

        # 6. 创建新记录
        ob_date = datetime.strptime(new_date, "%Y-%m-%d").date()
        new_ob = models.OpeningBalance(
            account_id=cmd.account_id,
            date_l1=ob_date,
            cash_balance_l1=new_cash,
            bank_balance_l1=new_bank,
            accounts_receivable_l1=new_ar,
            inventory_value_l1=new_inv,
            fixed_assets_original_l1=new_fa,
            accumulated_depreciation_l1=new_dep,
            intangible_assets_original_l1=new_ia,
            accumulated_amortization_l1=new_amort,
            accounts_payable_l1=new_ap,
            tax_payable_l1=new_tax,
            long_term_borrowings_l1=new_ltb,
            paid_in_capital_l1=new_pic,
            retained_earnings_l1=new_re,
        )
        db.add(new_ob)
        db.flush()

        # 7. 重新过账
        lines = []
        for code, field in [(CASH_ON_HAND, new_cash), (BANK_DEPOSITS, new_bank), (ACCOUNTS_RECEIVABLE, new_ar),
                            (INVENTORY_GOODS, new_inv), (FIXED_ASSETS, new_fa), (INTANGIBLE_ASSETS, new_ia)]:
            val = to_decimal(field)
            if val > 0:
                lines.append({"account_code": code, "debit": val, "credit": Decimal("0")})
        for code, field in [(ACCUMULATED_DEPRECIATION, new_dep), (ACCUMULATED_AMORTIZATION, new_amort), (ACCOUNTS_PAYABLE, new_ap),
                            (TAXES_PAYABLE, new_tax), (LONG_TERM_LOANS, new_ltb), (PAID_IN_CAPITAL, new_pic),
                            (PROFIT_DISTRIBUTION, new_re)]:
            val = to_decimal(field)
            if val > 0:
                lines.append({"account_code": code, "debit": Decimal("0"), "credit": val})
        from finance_integration import post_journal
        post_journal(db, cmd.account_id, EntityType.OPENING_BALANCE.value, {
            "lines": lines,
            "date": new_date,
            "source_model": EntityType.OPENING_BALANCE.value,
            "source_id": new_ob.id,
        })

        # 8. 同步 BankAccount：扣回旧银行余额，加上新银行余额
        bank_account = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == cmd.account_id,
        ).order_by(models.BankAccount.id.asc()).first()
        if bank_account:
            old_bank_val = to_decimal(old_ob.bank_balance_l1)
            new_bank_val = to_decimal(new_bank)
            bank_account.balance_l4 = (to_decimal(bank_account.balance_l4) - old_bank_val + new_bank_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # 9. 日志
        log_op(db, cmd.account_id, "update", EntityType.OPENING_BALANCE.value, new_ob.id,
             f"更新期初余额: {new_date}（原记录 {old_ob.id} 已冲红）", operator=cmd.operator)
        db.flush()
        return new_ob


# ═══════════════════════════════════════════════════════════
# 2.5 DeleteOpeningBalance — 删除期初余额（冲红凭证 + 标记作废）
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteOpeningBalance(Command):
    opening_balance_id: int = 0


@register(DeleteOpeningBalance)
class DeleteOpeningBalanceHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    def handle(self, cmd: DeleteOpeningBalance, db: Any) -> bool:
        ob = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.id == cmd.opening_balance_id,
            models.OpeningBalance.account_id == cmd.account_id,
            models.OpeningBalance.is_reversed == False,
        ).first()
        if not ob:
            return False

        # 0.5 门禁：账套已有业务凭证时禁止删除期初
        from services.opening_balance_lock import assert_no_posted_business
        assert_no_posted_business(db, cmd.account_id, "删除")

        # 1. 冲红原凭证
        from finance_integration import reverse_journal
        reverse_journal(db, cmd.account_id, EntityType.OPENING_BALANCE.value, ob.id, force=True)

        # 2. 扣回 BankAccount 已同步的银行余额
        bank_account = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == cmd.account_id,
        ).order_by(models.BankAccount.id.asc()).first()
        if bank_account:
            old_bank_val = to_decimal(ob.bank_balance_l1)
            bank_account.balance_l4 = (to_decimal(bank_account.balance_l4) - old_bank_val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # 3. 标记作废
        ob.is_reversed = True
        db.flush()

        log_op(db, cmd.account_id, "delete", EntityType.OPENING_BALANCE.value, ob.id,
             f"删除期初余额: {ob.date_l1}（已冲红凭证）", operator=cmd.operator)
        db.flush()
        return True


# ═══════════════════════════════════════════════════════════
# 3. CreateCashFlowTransaction — 创建现金流水
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateCashFlowTransaction(Command):
    type: str = ""                          # inflow / outflow
    amount: Any = None                      # Decimal
    description: str = ""
    transaction_date: str = ""              # YYYY-MM-DD
    counter_account_code: str      # 对方科目编码（分类按它派生，#216）
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None


@register(CreateCashFlowTransaction)
class CreateCashFlowTransactionHandler(CommandHandler):
    @writes(CashFlowTransaction.amount_l1)
    @writes(CashFlowTransaction.flow_category_l2)
    @writes(CashFlowTransaction.transaction_date_l1)
    def handle(self, cmd: CreateCashFlowTransaction, db: Any) -> Any:
        # 1. 分类按业务事实（对方科目）派生（#216）：命令层不再接受调用方传分类字面量，
        #    未传也不再静默兑默认；派生判定唯一入口在 enums
        flow_category = derive_flow_category(
            flow_business_kind_for_counter_account(cmd.counter_account_code))
        transaction = models.CashFlowTransaction(
            account_id=cmd.account_id,
            type=cmd.type,
            amount_l1=cmd.amount,
            flow_category_l2=flow_category,
            description=cmd.description,
            transaction_date_l1=datetime.strptime(cmd.transaction_date, "%Y-%m-%d"),
            source_type=cmd.related_entity_type,
            source_id=cmd.related_entity_id,
        )
        db.add(transaction)
        db.flush()

        # 2. 过账到总账：对方科目就是这笔流水的业务事实，直接用它，不按分类再猜一次。
        #    缺值即拒（TRUTH_SOURCE_FIELD_MISSING），不存在即拒（给合法值清单）。
        from finance_integration import post_journal
        counter_account = cmd.counter_account_code
        if not counter_account:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "counter_account_code", "field_label": "对方科目"},
            )
        if not account_code_exists(counter_account):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "counter_account_code", "field_label": "对方科目",
                      "details": errors.legal_values_text(
                          [entry[0] for entry in CHART_OF_ACCOUNTS])},
            )
        post_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, {
            "amount": cmd.amount,
            "direction": cmd.type,
            "flow_category": flow_category,
            "counter_account": counter_account,
            "date": cmd.transaction_date,
            "source_model": EntityType.CASH_FLOW.value,
            "source_id": transaction.id,
        })

        # 3. 日志
        log_op(db, cmd.account_id, "create", EntityType.CASH_FLOW.value, transaction.id,
             f"创建现金流水: {cmd.type} {cmd.amount}", operator=cmd.operator)
        db.flush()
        return transaction


# ═══════════════════════════════════════════════════════════
# 4. UpdateCashFlowTransaction — 更新现金流水
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateCashFlowTransaction(Command):
    transaction_id: int = 0
    type: Optional[str] = None
    amount: Any = None                      # Optional[Decimal]
    description: Optional[str] = None
    transaction_date: Optional[str] = None  # YYYY-MM-DD
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None
    # flow_category 入参已随 #216 撤销：分类由引擎按业务事实派生，命令层
    # 不再接受调用方传分类字面量；更新不改业务事实，分类维持原派生值


@register(UpdateCashFlowTransaction)
class UpdateCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: UpdateCashFlowTransaction, db: Any) -> Any:
        # 1. 查记录
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "现金流水", "order_id": cmd.transaction_id})

        if getattr(transaction, "is_reversed", False):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已冲红，禁止更新"},
                ai_instruction="STOP_RETRYING. 已冲红的现金流水不能更新，如需调整请创建新记录。",
            )

        # 2. 冲红原总账凭证（不修改 AccountMove，只 INSERT 反向凭证）
        from finance_integration import reverse_journal, post_journal
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)

        # 3. 更新业务字段
        if cmd.type is not None:
            transaction.type = cmd.type
        if cmd.amount is not None:
            transaction.amount_l1 = cmd.amount
        if cmd.description is not None:
            transaction.description = cmd.description
        if cmd.transaction_date is not None:
            try:
                transaction.transaction_date_l1 = datetime.strptime(cmd.transaction_date, "%Y-%m-%d")
            except ValueError:
                raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": cmd.transaction_date})
        if cmd.related_entity_type is not None:
            transaction.source_type = cmd.related_entity_type
        if cmd.related_entity_id is not None:
            transaction.source_id = cmd.related_entity_id

        # 4. 重新生成总账凭证
        counter_account = getattr(cmd, "counter_account_code", None)
        if not counter_account:
            counter_account = ACCOUNTS_PAYABLE
        if not counter_account or counter_account == ACCOUNTS_PAYABLE:
            mapping = {
                ("operating", "inflow"): MAIN_BUSINESS_INCOME,
                ("operating", "outflow"): SELLING_EXPENSES,
                ("investing", "inflow"): ASSET_DISPOSAL_GAINS,
                ("investing", "outflow"): FIXED_ASSETS,
                ("financing", "inflow"): SHORT_TERM_LOANS,
                ("financing", "outflow"): LONG_TERM_LOANS,
            }
            counter_account = mapping.get((transaction.flow_category_l2, transaction.type), ACCOUNTS_PAYABLE)
        post_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, {
            "amount": transaction.amount_l1,
            "direction": transaction.type,
            "flow_category": transaction.flow_category_l2,
            "counter_account": counter_account,
            "date": transaction.transaction_date_l1.strftime("%Y-%m-%d"),
            "source_model": EntityType.CASH_FLOW.value,
            "source_id": transaction.id,
        })

        # 5. 日志
        log_op(db, cmd.account_id, "update", EntityType.CASH_FLOW.value, cmd.transaction_id,
             f"更新现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return transaction


# ═══════════════════════════════════════════════════════════
# 5. DeleteCashFlowTransaction — 删除现金流水
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteCashFlowTransaction(Command):
    transaction_id: int = 0


@register(DeleteCashFlowTransaction)
class DeleteCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: DeleteCashFlowTransaction, db: Any) -> Any:
        # 1. 查记录
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "现金流水", "order_id": cmd.transaction_id})

        if getattr(transaction, "is_reversed", False):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已被冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该现金流水已冲红。",
            )

        # 2. 冲红总账凭证 + 标记已冲红（不物理删除，保留审计轨迹）
        from finance_integration import reverse_journal
        from datetime import datetime
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)
        transaction.is_reversed = True
        transaction.reversed_at = datetime.now()

        log_op(db, cmd.account_id, "delete", EntityType.CASH_FLOW.value, cmd.transaction_id,
             f"删除(冲红)现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return True


# ═══════════════════════════════════════════════════════════
# 6. ReverseJournal — 通用凭证冲红命令（统一入口）
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseJournal(Command):
    """通用凭证冲红命令

    包装 finance_integration.reverse_journal 为统一 Command 入口。
    安全约束：
    - source_type + source_id 必填，精确定位原凭证
    - 默认 reversal_date=None（用原凭证日期，见设计决策 D-8；业务日期不得用当前日期兜底的一般原则见 BR-21）
    - force=True 时跳过幂等防御（用于重建场景）
    """
    source_type: str
    source_id: int
    reversal_date: Optional[str] = None    # YYYY-MM-DD，默认用原凭证日期
    force: bool = False


@register(ReverseJournal)
class ReverseJournalHandler(CommandHandler):
    def handle(self, cmd: ReverseJournal, db: Any) -> Any:
        from finance_integration import reverse_journal
        from datetime import datetime as _dt

        reversal_date = None
        if cmd.reversal_date:
            try:
                reversal_date = _dt.strptime(cmd.reversal_date, "%Y-%m-%d").date()
            except ValueError:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"reversal_date 格式错误: {cmd.reversal_date}，应为 YYYY-MM-DD"},
                )

        move = reverse_journal(
            db, cmd.account_id, cmd.source_type, cmd.source_id,
            reversal_date=reversal_date, force=cmd.force,
        )
        if not move:
            return {
                "message": "无原凭证可冲红（可能已冲红或不存在）",
                "source_model": cmd.source_type,
                "source_id": cmd.source_id,
            }

        log_op(db, cmd.account_id, "reverse", cmd.source_type, cmd.source_id,
               f"冲红凭证: {cmd.source_type}#{cmd.source_id} → move#{move.id}",
               operator=cmd.operator)

        return {
            "message": "凭证冲红成功",
            "source_model": cmd.source_type,
            "source_id": cmd.source_id,
            "reversal_move_id": move.id,
        }


# ═══════════════════════════════════════════════════════════
# 7. ReverseBankTransaction — 银行流水冲红命令
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseBankTransaction(Command):
    """银行流水冲红命令

    包装 reversal_ops.reverse_bank_transaction 为统一 Command 入口。
    手录流水无凭证 → 镜像流水冲红（现金流净额归零）；利息/手续费有 BANK_ENTRY
    凭证 → 凭证+流水双冲（reverse_journal 无凭证时返回 None，不报错）。
    同时反向 BankTransaction 流水，原记录保留留审计。
    """
    bank_transaction_id: int = 0


@register(ReverseBankTransaction)
class ReverseBankTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseBankTransaction, db: Any) -> Any:
        from commands.reversal_ops import reverse_bank_transaction

        tx = db.query(models.BankTransaction).filter(
            models.BankTransaction.id == cmd.bank_transaction_id,
            models.BankTransaction.account_id == cmd.account_id,
        ).first()
        if not tx:
            raise BusinessError(
                code=ErrorCode.CASH_FLOW_NOT_FOUND,
                data={"transaction_id": cmd.bank_transaction_id},
            )

        if getattr(tx, "is_reversed", False):
            # 幂等：重复冲红不报错、不再生成第二条镜像流水
            return {
                "message": "银行流水已冲红，未重复生成冲销流水",
                "bank_transaction_id": cmd.bank_transaction_id,
                "is_reversed": True,
            }

        result = reverse_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
        if not result:
            return {
                "message": "无原凭证可冲红（可能已冲红或非银行手续费凭证）",
                "bank_transaction_id": cmd.bank_transaction_id,
            }

        log_op(db, cmd.account_id, "reverse", "bank_transaction", cmd.bank_transaction_id,
               f"冲红银行流水: {tx.transaction_type} {tx.amount_l1}",
               operator=cmd.operator)

        return {
            "message": "银行流水冲红成功",
            "bank_transaction_id": cmd.bank_transaction_id,
        }


# ═══════════════════════════════════════════════════════════
# 7. ReverseCashFlowTransaction — 红冲现金流水（命令层唯一入口）
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseCashFlowTransaction(Command):
    """红冲现金流水：冲红总账凭证 + 标记已冲红（不物理删除，保留审计轨迹）。

    展示层（routers/cash_flows）只 dispatch，凭证冲红原语不得在路由层直调——
    命令层才是校验、幂等与审计的落点。
    """
    transaction_id: int = 0


@register(ReverseCashFlowTransaction)
class ReverseCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseCashFlowTransaction, db: Any) -> Any:
        transaction = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id == cmd.transaction_id,
            models.CashFlowTransaction.account_id == cmd.account_id,
        ).first()
        if not transaction:
            raise BusinessError(
                code=ErrorCode.CASH_FLOW_NOT_FOUND,
                data={"transaction_id": cmd.transaction_id},
            )

        if transaction.is_reversed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"现金流水 #{cmd.transaction_id} 已被冲红，不可重复操作"},
                ai_instruction="STOP_RETRYING. 该现金流水已冲红。",
            )

        # 冲红总账凭证（reverse_journal 自带幂等）
        from finance_integration import reverse_journal
        reverse_journal(db, cmd.account_id, EntityType.CASH_FLOW.value, transaction.id)

        transaction.is_reversed = True
        transaction.reversed_at = datetime.now()

        log_op(db, cmd.account_id, "reverse", EntityType.CASH_FLOW.value, cmd.transaction_id,
               f"红冲现金流水: {transaction.type} {transaction.amount_l1}", operator=cmd.operator)
        db.flush()
        return {"transaction_id": cmd.transaction_id, "is_reversed": True}


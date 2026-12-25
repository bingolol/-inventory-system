"""财务 Command + Handler — 3个命令覆盖期初余额+现金流水业务操作

从 routers/opening_balances.py + routers/cash_flows.py 逻辑提取，Command 模式封装。
每个 Handler 包含：数据校验 → ORM 操作 → 日志记录。
"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
import errors
from errors import BusinessError, ErrorCode
from enums import derive_flow_category, flow_business_kind_for_counter_account
from lineage import writes
from utils import to_decimal
from utils.price import ROUND_HALF_UP
from account_codes import (
    BANK_DEPOSITS, CHART_OF_ACCOUNTS, account_code_exists, ACCOUNTS_PAYABLE,
    ASSET_DISPOSAL_GAINS, FIXED_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS,
    MAIN_BUSINESS_INCOME, SELLING_EXPENSES, SHORT_TERM_LOANS,
)
from crud.finance.opening_balances import OPENING_CREDITS, OPENING_DEBITS
from operation_result import EntityType
from services.manual_cash_policy import require_manual_cash_writes_enabled
from models import BankAccount, CashFlowTransaction, OpeningBalance


# ═══════════════════════════════════════════════════════════
# 1. CreateOpeningBalance — 创建期初余额
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateOpeningBalance(Command):
    # 期初凭证记在 date 当天：补期初（含 force 确认遮蔽原期初）不得写入已月结月份
    business_date_field = "date"
    period_closed_action = "补记期初余额"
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
    force: bool = False                     # 用户已确认冲红旧期初重建，或确认期初晚于业务仍挂账
    # 期初存货明细：[{product_id, quantity, unit_cost}]；给了明细就与 inventory_value 配对
    items: Any = None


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
        if to_decimal(cmd.cash_balance):
            require_manual_cash_writes_enabled()
        # 1. 校验：日期不能重复
        ob_date = datetime.strptime(cmd.date, "%Y-%m-%d").date()
        existing = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.account_id == cmd.account_id,
            models.OpeningBalance.date_l1 == ob_date,
            models.OpeningBalance.is_reversed == False,
        ).first()
        if existing:
            raise BusinessError(code=ErrorCode.BALANCE_ALREADY_EXISTS, data={"date": cmd.date})

        # 1.5 门禁分两档，各自独立判定：
        # 档1 旧期初替换（与有没有业务凭证无关）：旧期初已影响后续业务时直接拒绝自动替换
        #     并带出影响范围；没有影响才走显式确认后的冲红重建。
        # 档2 无原期初但已有过账业务凭证：同样要显式确认。
        from services.opening_balance_lock import posted_business_move_count
        from services.opening_balance_rebuild import (
            analyze_opening_impact, list_active_opening_balances,
        )
        active_openings = list_active_opening_balances(db, cmd.account_id)
        previous_opening = active_openings[-1] if active_openings else None
        business_moves = 0
        if active_openings:
            impact = analyze_opening_impact(db, cmd.account_id, active_openings, ob_date)
            if impact is not None:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_REBUILD_BLOCKED,
                    data={
                        **impact,
                        "date": cmd.date,
                        "previous_id": previous_opening.id,
                        "previous_date": previous_opening.date_l1.isoformat(),
                    },
                )
            if not cmd.force:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED,
                    data={
                        "date": cmd.date,
                        "previous_date": previous_opening.date_l1.isoformat(),
                        "previous_id": previous_opening.id,
                        "require_confirm": True,
                    },
                )
            if any(to_decimal(opening.cash_balance_l1) for opening in active_openings):
                require_manual_cash_writes_enabled()
        else:
            business_moves = posted_business_move_count(db, cmd.account_id)
            if business_moves and not cmd.force:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_LATE_CONFIRM_REQUIRED,
                    data={
                        "date": cmd.date,
                        "move_count": business_moves,
                        "require_confirm": True,
                    },
                )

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

        # 2.5 期初存货明细：先算出明细合计，与 inventory_value 配对
        #     单位成本取 6 位、行金额按 2 位舍入后再求和，避免逐行截断累积出分差。
        #     差额只能是舍入尾差（<= 0.01×行数），对不上就是漏了或错填了商品。
        item_plan: list[tuple[int, int, Decimal]] = []
        if cmd.items:
            seen: set[int] = set()
            items_total = Decimal("0")
            for raw in cmd.items:
                get = (lambda key: raw.get(key)) if isinstance(raw, dict) else (lambda key: getattr(raw, key))
                product_id = int(get("product_id"))
                quantity = int(get("quantity"))
                unit_cost = to_decimal(get("unit_cost"))
                if product_id <= 0 or quantity <= 0:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"期初存货明细有非法行：product_id={product_id}, quantity={quantity}"},
                        ai_instruction="STOP_RETRYING. 期初明细的数量必须大于 0，商品 ID 必须真实存在。",
                    )
                if product_id in seen:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"期初存货明细里商品 {product_id} 出现了多次，请合并成一行"},
                        ai_instruction="STOP_RETRYING. 同一商品只能有一行期初明细。",
                    )
                seen.add(product_id)
                product = db.query(models.Product).filter(
                    models.Product.id == product_id,
                    models.Product.account_id == cmd.account_id,
                ).first()
                if product is None:
                    raise BusinessError(
                        code=ErrorCode.PRODUCT_NOT_FOUND, data={"product_id": product_id},
                        ai_instruction="STOP_RETRYING. 期初明细里的商品不在当前账本，先建商品再建期初。",
                    )
                if not product.track_inventory_l3:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": f"商品 {product.name} 不跟踪库存，不能进期初存货明细"},
                        ai_instruction="STOP_RETRYING. 只有跟踪库存的商品才能有期初数量。",
                    )
                # 0 成本期初入库会让这批库存没有成本基础（出库成本、毛利都算不出来），
                # 与盘盈入库的零成本拦截同口径：先给出真实单价，或改走采购入库。
                if unit_cost <= 0:
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        data={"details": (
                            f"期初存货明细里商品 {product.name} 的单位成本是 {unit_cost}："
                            "按 0 成本建期初会让这批库存没有成本基础，后续出库成本与毛利都无法计算。"
                        )},
                        ai_instruction=(
                            "STOP_RETRYING. 期初存货需要非零成本：填真实的进货单价（unit_cost>0）；"
                            "拿不到单价的存货先不要进期初，等采购入库时再建立成本。"
                        ),
                    )
                line_amount = (Decimal(quantity) * unit_cost).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
                items_total += line_amount
                item_plan.append((product_id, quantity, unit_cost))

            items_total = items_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            inventory_value = to_decimal(cmd.inventory_value).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            diff = (items_total - inventory_value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if diff != Decimal("0"):
                raise BusinessError(
                    code=ErrorCode.BALANCE_SHEET_UNBALANCED,
                    data={
                        "items_total": str(items_total),
                        "inventory_value": str(inventory_value),
                        "difference": str(diff),
                        "details": (
                            f"期初存货明细合计 {items_total} 与存货总额 inventory_value "
                            f"{inventory_value} 不一致，差额 {diff}。"
                            "两处描述的是同一批存货，必须对上；差额只能来自舍入尾差。"
                        ),
                    },
                    ai_instruction=(
                        "STOP_RETRYING. 期初存货明细与存货总额不平：先核对每个商品的数量与单价，"
                        "或修正 inventory_value，不要用默认值把差额抹平。"
                    ),
                )
        elif to_decimal(cmd.inventory_value) > 0:
            # 只有总额没有明细：明细库存仍是空的，采购/销售做不了，届时一定有人
            # 想去用盘盈补——那是把业主自有存货记成白得的货。这里留下日志便于追。
            import logging
            logging.getLogger("inventory").info(
                "[OpeningBalance] 账套 %s 期初存货 %s 未提供明细（items），"
                "库存明细仍为空；如需要按商品管理库存请在 items 里列出",
                cmd.account_id, cmd.inventory_value,
            )

        # 2.8 重建前核对与快照：旧期初未影响后续业务时才允许冲红重建；
        #     先核对旧期初凭证与逐商品库存，并记下重建前银行账户余额、总账净额与库存聚合，
        #     供重建后复核与失败回滚使用。
        rebuild_mode = bool(active_openings)
        old_bank_sum = Decimal("0")
        old_inventory_sum = Decimal("0")
        pre_ledger_nets: dict[str, Decimal] = {}
        pre_stock: dict[int, tuple[Decimal, Decimal]] = {}
        pre_bank_balances: dict[int, Decimal] = {}
        bank_accounts: list[models.BankAccount] = []
        if rebuild_mode:
            from services.opening_balance_rebuild import (
                ledger_net_for_code, stock_aggregates, verify_openings_before_rebuild,
            )
            mismatches = verify_openings_before_rebuild(db, cmd.account_id, active_openings)
            old_bank_sum = sum(
                (to_decimal(opening.bank_balance_l1) for opening in active_openings),
                Decimal("0"),
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            old_inventory_sum = sum(
                (to_decimal(opening.inventory_value_l1) for opening in active_openings),
                Decimal("0"),
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            bank_accounts = db.query(models.BankAccount).filter(
                models.BankAccount.account_id == cmd.account_id,
            ).order_by(models.BankAccount.id.asc()).all()
            ledger_1002 = ledger_net_for_code(db, cmd.account_id, BANK_DEPOSITS)
            if bank_accounts:
                for account_row in bank_accounts:
                    pre_bank_balances[account_row.id] = to_decimal(
                        account_row.balance_l4).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                bank_total = sum(pre_bank_balances.values(), Decimal("0")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
                if bank_total != ledger_1002:
                    mismatches.append({
                        "kind": "bank",
                        "message": (
                            f"逐户银行核对不一致：银行账户余额合计 {bank_total} 与总账 {BANK_DEPOSITS} "
                            f"净额 {ledger_1002} 不一致（"
                            + "、".join(f"#{row.id}={pre_bank_balances[row.id]}" for row in bank_accounts)
                            + "）"),
                    })
                if old_bank_sum > 0 and pre_bank_balances[bank_accounts[0].id] < old_bank_sum:
                    mismatches.append({
                        "kind": "bank",
                        "message": (
                            f"逐户银行核对不一致：主账户 #{bank_accounts[0].id} 余额 "
                            f"{pre_bank_balances[bank_accounts[0].id]} 不足以冲回旧期初银行余额 {old_bank_sum}"),
                    })
            elif old_bank_sum > 0 and ledger_1002 != old_bank_sum:
                mismatches.append({
                    "kind": "bank",
                    "message": (
                        f"逐户银行核对不一致：账套没有银行账户，但总账 {BANK_DEPOSITS} 净额 {ledger_1002} "
                        f"与旧期初银行余额 {old_bank_sum} 不一致"),
                })
            if mismatches:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED,
                    data={
                        "details": "；".join(item["message"] for item in mismatches),
                        "mismatches": mismatches,
                    },
                )
            pre_ledger_nets = {
                BANK_DEPOSITS: ledger_1002,
                INVENTORY_GOODS: ledger_net_for_code(db, cmd.account_id, INVENTORY_GOODS),
            }
            pre_stock = stock_aggregates(db, cmd.account_id)

        # 3. 重建旧期初：冲红旧期初凭证与逐商品库存流水，冲回银行缓存；旧记录保留为历史
        reversal_move_ids: dict[int, int] = {}
        if rebuild_mode:
            from finance_integration import reverse_journal
            from services.opening_balance_rebuild import reverse_opening_stock_moves
            for old in active_openings:
                reversed_move = reverse_journal(
                    db, cmd.account_id, EntityType.OPENING_BALANCE.value, old.id,
                    reversal_date=old.date_l1,
                )
                if reversed_move is None:
                    raise BusinessError(
                        code=ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED,
                        data={
                            "details": f"旧期初 #{old.id} 冲红凭证生成失败",
                            "mismatches": [{
                                "kind": "ledger", "opening_id": old.id,
                                "message": f"旧期初 #{old.id} 冲红凭证生成失败",
                            }],
                        },
                    )
                reversal_move_ids[old.id] = reversed_move.id
                reverse_opening_stock_moves(db, cmd.account_id, old, operator=cmd.operator)
                if old_bank_sum > 0 and bank_accounts:
                    main_bank = bank_accounts[0]
                    main_bank.balance_l4 = (
                        to_decimal(main_bank.balance_l4) - to_decimal(old.bank_balance_l1)
                    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                old.is_reversed = True
                db.flush()

        # 4. 创建 ORM 对象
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
        for code, field in OPENING_DEBITS:
            val = to_decimal(getattr(cmd, field))
            if val > 0:
                lines.append({"account_code": code, "debit": val, "credit": Decimal("0")})
        for code, field in OPENING_CREDITS:
            val = to_decimal(getattr(cmd, field))
            if val > 0:
                lines.append({"account_code": code, "debit": Decimal("0"), "credit": val})
        from finance_integration import post_journal
        post_journal(db, cmd.account_id, EntityType.OPENING_BALANCE.value, {
            "lines": lines,
            "date": cmd.date,
            "source_model": EntityType.OPENING_BALANCE.value,
            "source_id": opening_balance.id,
        })

        # 4.5 期初存货明细入库：与总账凭证同一事务、同一 source_id。
        #     这是「总账 1405」与「库存明细」唯一成对的入口——只写一边就会
        #     出现有账无货或有货无账，差额无法解释。
        if item_plan:
            from engine_inventory import InventoryEngine
            inventory_engine = InventoryEngine(db)
            move_at = datetime.combine(ob_date, datetime.min.time())
            for item_product_id, item_quantity, item_unit_cost in item_plan:
                inventory_engine.inbound(
                    account_id=cmd.account_id,
                    product_id=item_product_id,
                    quantity=item_quantity,
                    unit_price=item_unit_cost,
                    source_type=EntityType.PRODUCT_OPENING.value,
                    source_id=opening_balance.id,
                    operator=cmd.operator,
                    move_date=move_at,
                )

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

        # 6. 重建后复核：总账、逐户银行、逐商品库存任一不一致都拒绝落库（事务回滚）
        if rebuild_mode:
            from services.opening_balance_rebuild import verify_rebuild_result
            new_bank = to_decimal(cmd.bank_balance).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            new_inventory = to_decimal(cmd.inventory_value).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            mismatches = verify_rebuild_result(
                db, cmd.account_id, active_openings, opening_balance, item_plan,
                pre_stock, pre_ledger_nets, old_bank_sum, new_bank,
                old_inventory_sum, new_inventory,
            )
            if bank_accounts:
                expected_first = (
                    pre_bank_balances[bank_accounts[0].id] - old_bank_sum + new_bank
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                for account_row in bank_accounts:
                    actual_balance = to_decimal(account_row.balance_l4).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP)
                    expected_balance = (
                        expected_first if account_row.id == bank_accounts[0].id
                        else pre_bank_balances[account_row.id]
                    )
                    if actual_balance != expected_balance:
                        mismatches.append({
                            "kind": "bank",
                            "message": (
                                f"逐户银行核对不一致：账户 #{account_row.id} 余额预期 "
                                f"{expected_balance}，实际 {actual_balance}"),
                        })
                ledger_1002 = ledger_net_for_code(db, cmd.account_id, BANK_DEPOSITS)
                bank_total = sum(
                    (to_decimal(account_row.balance_l4).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP) for account_row in bank_accounts),
                    Decimal("0"),
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if bank_total != ledger_1002:
                    mismatches.append({
                        "kind": "bank",
                        "message": (
                            f"逐户银行核对不一致：重建后银行账户余额合计 {bank_total} "
                            f"与总账 {BANK_DEPOSITS} 净额 {ledger_1002} 不一致"),
                    })
            if mismatches:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED,
                    data={
                        "details": "；".join(item["message"] for item in mismatches),
                        "mismatches": mismatches,
                    },
                )

        # 7. 日志（重建保留更正审计：逐条记录旧期初冲红，再记录新期初）
        summary = f"创建期初余额: {cmd.date}"
        if rebuild_mode:
            old_descriptions = []
            for old in active_openings:
                old_descriptions.append(
                    f"#{old.id} {old.date_l1}（银行 {old.bank_balance_l1} → "
                    f"{opening_balance.bank_balance_l1}，现金 {old.cash_balance_l1} → "
                    f"{opening_balance.cash_balance_l1}）")
                log_op(
                    db, cmd.account_id, "reverse", EntityType.OPENING_BALANCE.value, old.id,
                    f"重建期初冲红旧期初 #{old.id}（{old.date_l1}）：原凭证冲红为凭证 "
                    f"#{reversal_move_ids.get(old.id)}；原银行期初 {old.bank_balance_l1}、"
                    f"原存货期初 {old.inventory_value_l1} 已冲回，由新期初 #{opening_balance.id} 替换",
                    operator=cmd.operator,
                )
            summary += (
                "（冲红旧期初 " + "、".join(old_descriptions)
                + "；核对总账、逐户银行、逐商品库存通过）")
        elif business_moves:
            summary += f"（确认账套 {business_moves} 张已过账业务凭证仍按原口径挂账）"
        log_op(db, cmd.account_id, "create", EntityType.OPENING_BALANCE.value, opening_balance.id,
             summary, operator=cmd.operator)
        db.flush()
        return opening_balance


# ═══════════════════════════════════════════════════════════
# 3. CreateCashFlowTransaction — 创建现金流水
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class CreateCashFlowTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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
        require_manual_cash_writes_enabled()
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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
        require_manual_cash_writes_enabled()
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    transaction_id: int = 0


@register(DeleteCashFlowTransaction)
class DeleteCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: DeleteCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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
        # 手工现金写入未开放：现金流凭证不能经通用冲红入口绕过。
        # 入口闸与命令层其余停用入口同层，放在碰数据库之前
        if cmd.source_type == EntityType.CASH_FLOW.value:
            require_manual_cash_writes_enabled()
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """红冲现金流水：冲红总账凭证 + 标记已冲红（不物理删除，保留审计轨迹）。

    展示层（routers/cash_flows）只 dispatch，凭证冲红原语不得在路由层直调——
    命令层才是校验、幂等与审计的落点。
    """
    transaction_id: int = 0


@register(ReverseCashFlowTransaction)
class ReverseCashFlowTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseCashFlowTransaction, db: Any) -> Any:
        require_manual_cash_writes_enabled()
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


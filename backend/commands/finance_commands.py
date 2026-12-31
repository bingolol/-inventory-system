"""财务 Command + Handler — 3个命令覆盖期初余额+现金流水业务操作

从 routers/opening_balances.py + routers/cash_flows.py 逻辑提取，Command 模式封装。
每个 Handler 包含：数据校验 → ORM 操作 → 日志记录。
"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models

from .base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_bank import BANK_REVERSE_IMPACT
from commands.impact_readonly import READONLY_MUTATION_IMPACT
from commands.impact_journal_repair import JOURNAL_REPAIR_IMPACT, original_repair_source
from commands.impact_opening_binding import OPENING_BANK_BIND_IMPACT
from commands.impact_opening_create import (OPENING_CREATE_IMPACT, OPENING_REVERSE_IMPACT, opening_inputs, opening_dates, opening_lines, opening_exact_prior, old_opening_source)
from crud.base import log_op
import errors
from errors import BusinessError, ErrorCode
from enums import derive_flow_category, flow_business_kind_for_counter_account
from lineage import reads, writes
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP
from account_codes import (
    BANK_DEPOSITS, CHART_OF_ACCOUNTS, account_code_exists, ACCOUNTS_PAYABLE,
    ASSET_DISPOSAL_GAINS, FIXED_ASSETS, INVENTORY_GOODS, LONG_TERM_LOANS,
    MAIN_BUSINESS_INCOME, SELLING_EXPENSES, SHORT_TERM_LOANS,
)
from operation_result import EntityType
from services.manual_cash_policy import require_manual_cash_writes_enabled
from commands.contract import IdempotencyDecl
from commands.confirmation import ConfirmationDecl
from models import BankAccount, CashFlowTransaction, OpeningBalance, OpeningBalanceBankAllocation


def _validate_manual_cash_disabled(cmd, db):
    require_manual_cash_writes_enabled()


_MANUAL_CASH_DISABLED_CONTRACT = CommandContract(
    validation=(ValidationCheck("manual_cash_disabled", _validate_manual_cash_disabled),),
    audit=lambda cmd,db,result: (),  # no successful manual cash mutation exists
    impact=READONLY_MUTATION_IMPACT,
)


# ═══════════════════════════════════════════════════════════
# 1. CreateOpeningBalance — 创建期初余额
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateOpeningBalance(Command):
    # 期初凭证记在 date 当天：补期初（含 force 确认遮蔽原期初）不得写入已月结月份
    business_date_field = opening_dates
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
    bank_items: Any = None
    contract=CommandContract(validation=(ValidationCheck("actual_opening_sources",opening_inputs),),
        idempotency=IdempotencyDecl(lambda cmd,db:(cmd.date,cmd.items,cmd.bank_items,tuple(getattr(cmd,k) for k in ("cash_balance","bank_balance","accounts_receivable","inventory_value","fixed_assets_original","accumulated_depreciation","intangible_assets_original","accumulated_amortization","accounts_payable",EntityType.TAX_PAYABLE.value,"long_term_borrowings","paid_in_capital","retained_earnings"))),"完整生效期初日期、各项实际原始数额及逐项来源一致"),
        audit=lambda cmd,db,result:(AuditRecord("create",EntityType.OPENING_BALANCE.value,result.id,getattr(result,"_opening_audit_summary",f"创建期初余额: {cmd.date}")),),
        impact=OPENING_CREATE_IMPACT)

    def replay_if_already_applied(self,db):
        if to_decimal(self.cash_balance):return None
        return opening_exact_prior(self,db)


@register(CreateOpeningBalance)
class CreateOpeningBalanceHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    @writes(OpeningBalanceBankAllocation.amount_l1)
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
        # 1. 同日期的生效期初不再直接拒绝：与跨日期一样按替换口径处理——
        #    先过下方 1.5 档1 门禁（旧期初已影响后续业务则拒绝，未影响则需 force 确认），
        #    确认后冲红旧期初保留历史，新期初同日生效，与更正预览口径一致。
        ob_date = datetime.strptime(cmd.date, "%Y-%m-%d").date()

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

        # 2.5 期初存货明细：校验并与 inventory_value 配对（命令与更正预览共用同一入口）
        from services.opening_balance_rebuild import resolve_opening_items
        item_plan = resolve_opening_items(db, cmd.account_id, cmd.items, cmd.inventory_value)
        from services.opening_bank_allocations import resolve_bank_items, persist_allocations
        bank_plan = resolve_bank_items(db, cmd.account_id, cmd.bank_balance, cmd.bank_items,
                                       allow_unique=True, allow_pending=True)
        new_bank_allocations = {f.bank_account_id: f.amount for f in bank_plan}
        new_bank_pending = to_decimal(cmd.bank_balance) - sum(new_bank_allocations.values(), Decimal("0.00"))
        if not cmd.items and to_decimal(cmd.inventory_value) > 0:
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
        #     供重建后复核与失败回滚使用（与更正预览共用 collect_rebuild_state）。
        rebuild_mode = bool(active_openings)
        old_bank_sum = Decimal("0")
        old_bank_allocations = {}
        old_inventory_sum = Decimal("0")
        pre_ledger_nets: dict[str, Decimal] = {}
        pre_stock: dict[int, tuple[Decimal, Decimal]] = {}
        pre_bank_balances: dict[int, Decimal] = {}
        bank_accounts: list[models.BankAccount] = []
        if rebuild_mode:
            from services.opening_balance_rebuild import collect_rebuild_state
            bank_accounts = db.query(models.BankAccount).filter(
                models.BankAccount.account_id == cmd.account_id,
            ).order_by(models.BankAccount.id.asc()).all()
            pre_bank_balances = {
                account_row.id: to_decimal(account_row.balance_l4).quantize(
                    Q2, rounding=ROUND_HALF_UP)
                for account_row in bank_accounts
            }
            state = collect_rebuild_state(
                db, cmd.account_id, active_openings, bank_accounts, pre_bank_balances)
            mismatches = state["mismatches"]
            if mismatches:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED,
                    data={
                        "details": "；".join(item["message"] for item in mismatches),
                        "mismatches": mismatches,
                    },
                )
            old_bank_sum = state["old_bank_sum"]
            old_bank_allocations = state["old_bank_allocations"]
            old_inventory_sum = state["old_inventory_sum"]
            bank_accounts = state["bank_accounts"]
            pre_bank_balances = state["pre_bank_balances"]
            pre_ledger_nets = {
                BANK_DEPOSITS: state["ledger_1002"],
                INVENTORY_GOODS: state["ledger_1405"],
            }
            pre_stock = state["pre_stock"]

        # 3. 重建旧期初：冲红旧期初凭证与逐商品库存流水，冲回银行缓存；旧记录保留为历史
        if rebuild_mode:
            for old in active_openings:
                dispatch(ReverseOpeningSource(account_id=cmd.account_id,operator=cmd.operator,opening_id=old.id),db)

        # 4. 创建 ORM 对象
        opening_balance = models.OpeningBalance(
            account_id=cmd.account_id,
            date_l1=ob_date,
            bank_allocation_status=("allocated" if bank_plan else ("pending" if cmd.bank_balance > 0 else "not_applicable")),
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

        # 分户事实与原始单据一起保存，先于凭证锁定；后续绑定必须单独通过一次性保护。
        persist_allocations(db, opening_balance, bank_plan)

        # 4. 过账到总账：方向由金额正负号决定（负数未分配利润记借方 4104）
        lines = opening_lines(cmd)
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
        # 仅实际逐户来源分配改变子账；无银行的明确待分配总额不自动猜账户。
        for allocation in bank_plan:
            bank_account = db.query(models.BankAccount).filter_by(
                account_id=cmd.account_id, id=allocation.bank_account_id,
            ).one()
            bank_account.balance_l4 = (
                to_decimal(bank_account.balance_l4) + allocation.amount
            ).quantize(Q2, rounding=ROUND_HALF_UP)

        # 6. 重建后复核：总账、逐户银行、逐商品库存任一不一致都拒绝落库（事务回滚）
        if rebuild_mode:
            from services.opening_balance_rebuild import ledger_net_for_code, verify_rebuild_result
            new_bank = to_decimal(cmd.bank_balance).quantize(Q2, rounding=ROUND_HALF_UP)
            new_inventory = to_decimal(cmd.inventory_value).quantize(
                Q2, rounding=ROUND_HALF_UP)
            mismatches = verify_rebuild_result(
                db, cmd.account_id, active_openings, opening_balance, item_plan,
                pre_stock, pre_ledger_nets, old_bank_sum, new_bank,
                old_inventory_sum, new_inventory,
            )
            if bank_accounts:
                for account_row in bank_accounts:
                    actual_balance = to_decimal(account_row.balance_l4).quantize(
                        Q2, rounding=ROUND_HALF_UP)
                    expected_balance = (
                        pre_bank_balances[account_row.id]
                        - old_bank_allocations.get(account_row.id, Decimal("0.00"))
                        + new_bank_allocations.get(account_row.id, Decimal("0.00"))
                    ).quantize(Q2, rounding=ROUND_HALF_UP)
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
                        Q2, rounding=ROUND_HALF_UP) for account_row in bank_accounts),
                    Decimal("0"),
                ).quantize(Q2, rounding=ROUND_HALF_UP)
                if bank_total + new_bank_pending != ledger_1002:
                    mismatches.append({
                        "kind": "bank",
                        "message": (
                            f"逐户银行核对不一致：重建后银行账户余额合计 {bank_total} "
                            f"+ 有据待分配期初 {new_bank_pending} 与总账 {BANK_DEPOSITS} 净额 {ledger_1002} 不一致"),
                    })
            if mismatches:
                raise BusinessError(
                    code=ErrorCode.OPENING_BALANCE_REBUILD_CHECK_FAILED,
                    data={
                        "details": "；".join(item["message"] for item in mismatches),
                        "mismatches": mismatches,
                    },
                )

        # 7. 日志（更正保留审计：逐条记录旧期初冲红与更正前后对照，再记录新期初）
        summary = f"创建期初余额: {cmd.date}"
        if rebuild_mode:
            from services.opening_balance_rebuild import affected_periods, opening_total_assets
            period_labels = affected_periods(active_openings, ob_date)
            period_text = (f"{period_labels[0]}~{period_labels[-1]}"
                           if len(period_labels) > 1 else period_labels[0])
            old_descriptions = []
            for old in active_openings:
                old_descriptions.append(
                    f"#{old.id} {old.date_l1}（银行 {old.bank_balance_l1} → "
                    f"{opening_balance.bank_balance_l1}，存货 {old.inventory_value_l1} → "
                    f"{opening_balance.inventory_value_l1}）")
            old_total_assets = opening_total_assets(active_openings)
            new_total_assets = opening_total_assets([opening_balance])
            summary += (
                "（更正旧期初：冲红旧期初 " + "、".join(old_descriptions)
                + f"；总资产 {old_total_assets} → {new_total_assets}"
                + f"；影响期间 {period_text}"
                + "；核对总账、逐户银行、逐商品库存通过；影响期间期末余额复核通过）")
        elif business_moves:
            summary += f"（确认账套 {business_moves} 张已过账业务凭证仍按原口径挂账）"
        opening_balance._opening_audit_summary=summary
        db.flush()
        return opening_balance


@dataclass
class ReverseOpeningSource(Command):
    business_date_field = lambda cmd,db: old_opening_source(cmd,db)[0].date_l1
    period_closed_action="冲红实际旧期初"
    opening_id:int=0
    contract=CommandContract(validation=(ValidationCheck("actual_old_opening",old_opening_source),),
        audit=lambda cmd,db,result:(AuditRecord("reverse",EntityType.OPENING_BALANCE.value,cmd.opening_id,
            f"更正期初：冲红旧期初 #{cmd.opening_id}（{result['date']}），原凭证冲红为凭证 #{result['voucher_id']}；原银行与存货来源按实际冲回"),),impact=OPENING_REVERSE_IMPACT)


@register(ReverseOpeningSource)
class ReverseOpeningSourceHandler(CommandHandler):
    def handle(self,cmd,db):
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        from finance_integration import reverse_journal, require_reversal_move
        from services.opening_balance_rebuild import reverse_opening_stock_moves
        frame=db.info.get(IMPACT_FRAME_KEY)
        if frame is None or type(frame.cmd) is not ReverseOpeningSource or frame.parent is None or type(frame.parent.cmd) is not CreateOpeningBalance:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"旧期初冲红必须隶属正式更正父命令"})
        old,original,_stock,allocations=old_opening_source(cmd,db)
        mirror=require_reversal_move(reverse_journal(db,cmd.account_id,EntityType.OPENING_BALANCE.value,old.id,reversal_date=old.date_l1),"原期初",old.id)
        if mirror.reversed_entry_id!=original.id:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"旧期初实际反向凭证不对应原件"})
        reverse_opening_stock_moves(db,cmd.account_id,old,operator=cmd.operator)
        for allocation in allocations:
            bank=db.query(models.BankAccount).filter_by(account_id=cmd.account_id,id=allocation.bank_account_id).one()
            bank.balance_l4=(to_decimal(bank.balance_l4)-allocation.amount_l1).quantize(Q2,rounding=ROUND_HALF_UP)
        old.is_reversed=True
        db.flush()
        return {"opening_id":old.id,"voucher_id":mirror.id,"date":old.date_l1.isoformat()}


# ═══════════════════════════════════════════════════════════
# 3. CreateCashFlowTransaction — 创建现金流水
# ═══════════════════════════════════════════════════════════

def _opening_binding_date(cmd, db):
    from services.opening_bank_allocations import load_opening
    return load_opening(db, cmd.account_id, cmd.opening_id).date_l1


def _validate_opening_binding(cmd, db):
    from services.opening_bank_allocations import validate_binding
    _opening, plan = validate_binding(db, cmd.account_id, cmd.opening_id, cmd.bank_items)
    cmd.allocation_summary = "、".join(f"银行 #{f.bank_account_id} {f.amount}元" for f in plan)


def _audit_opening_binding(cmd, db, result):
    from commands.contract import AuditRecord
    return (AuditRecord(
        "bind_bank_allocations", EntityType.OPENING_BALANCE.value, cmd.opening_id,
        f"明确绑定期初银行分配：{cmd.allocation_summary}；没有再次过账",
        business_source={"opening_balance_id": cmd.opening_id, "bank_items": result["bank_items"]},
    ),)


@dataclass
class BindOpeningBankAllocations(Command):
    """明确分配已登记、未绑定银行期初；不重复登记总账凭证。"""
    business_date_field = _opening_binding_date
    period_closed_action = "绑定期初银行分配"
    opening_id: int = 0
    bank_items: Any = None

    contract = CommandContract(
        validation=(ValidationCheck("有效待分配原期初、实际逐户金额及期间和后续业务", _validate_opening_binding),),
        idempotency=IdempotencyDecl(
            key="opening_id", source="原有效期初ID同账唯一；同一分户事实返回原分配ID，变化走期初更正",
        ),
        audit=_audit_opening_binding, impact=OPENING_BANK_BIND_IMPACT,
        confirmation=ConfirmationDecl(summary="绑定期初 #{opening_id} 的实际银行分配：{allocation_summary}"),
    )

    def replay_if_already_applied(self, db):
        from services.opening_bank_allocations import binding_replay
        return binding_replay(db, self.account_id, self.opening_id, self.bank_items)


@reads(BankAccount.balance_l4)
def preview_opening_bank_binding(db, account_id, opening_id, bank_items):
    """MCP只读预演与正式绑定共用原单、原凭证、影响日期、实际余额核验。"""
    from services.opening_bank_allocations import (
        binding_replay, validate_binding, require_zero_unallocated_banks,
    )
    replay = binding_replay(db, account_id, opening_id, bank_items)
    if replay is not None:
        return replay
    opening, plan = validate_binding(db, account_id, opening_id, bank_items)
    banks = db.query(BankAccount).filter_by(account_id=account_id).all()
    require_zero_unallocated_banks([(bank.id, bank.balance_l4) for bank in banks])
    return {
        "opening_id": opening.id, "bank_items": [
            {"bank_account_id": f.bank_account_id, "amount": str(f.amount)} for f in plan
        ], "bank_allocation_status": "pending", "idempotent_replay": False,
    }


@register(BindOpeningBankAllocations)
class BindOpeningBankAllocationsHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    @writes(OpeningBalanceBankAllocation.amount_l1)
    def handle(self, cmd, db):
        from services.opening_bank_allocations import (
            validate_binding, require_zero_unallocated_banks, persist_allocations,
            read_allocations, binding_result,
        )
        opening, plan = validate_binding(db, cmd.account_id, cmd.opening_id, cmd.bank_items)
        banks = {bank.id: bank for bank in db.query(BankAccount).filter_by(account_id=cmd.account_id)}
        require_zero_unallocated_banks([(b.id, b.balance_l4) for b in banks.values()])
        persist_allocations(db, opening, plan)
        for f in plan:
            banks[f.bank_account_id].balance_l4 = f.amount
        db.flush()
        return binding_result(opening, read_allocations(db, opening))


@dataclass(kw_only=True)
class CreateCashFlowTransaction(Command):
    contract = _MANUAL_CASH_DISABLED_CONTRACT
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
    contract = _MANUAL_CASH_DISABLED_CONTRACT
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
    contract = _MANUAL_CASH_DISABLED_CONTRACT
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

def _reverse_journal_date(cmd, db):
    """凭证冲红的实际入账日期：默认按原凭证日期纳入月结闸门。

    已冲红或找不到可冲原凭证时返回 None（原样重试由 Handler 幂等返回，不因后来
    月结被拒）；显式 reversal_date 时以它为准；force 语义与 reverse_journal 一致。
    """
    if cmd.reversal_date:
        return cmd.reversal_date
    from finance_integration import find_reversible_original_move
    from services.accounting_periods import get_ledger
    ledger = get_ledger(db, cmd.account_id)
    if ledger is None:
        return None
    original = find_reversible_original_move(
        db, ledger.id, cmd.source_type, cmd.source_id, force=cmd.force)
    return original.date_l1 if original is not None else None


@dataclass
class ReverseJournal(Command):
    business_date_field = _reverse_journal_date  # 按原凭证日期过月结闸门，已结账月份不直接回写
    period_closed_action = "红冲凭证"
    """通用凭证冲红命令

    包装 finance_integration.reverse_journal 为统一 Command 入口。
    安全约束：
    - source_type + source_id 必填，精确定位原凭证
    - 默认 reversal_date=None（用原凭证日期，见设计决策 D-8；业务日期不得用当前日期兜底的一般原则见 BR-21）
    - force=True 时跳过幂等防御（用于重建场景）
    """
    contract=CommandContract(validation=(ValidationCheck("verified_original_bank_repair",original_repair_source),),
         audit=lambda cmd,db,result: (AuditRecord("reverse",cmd.source_type,cmd.source_id,f"补冲已完整资金镜像的原凭证 → move#{result['reversal_move_id']}"),),
         impact=JOURNAL_REPAIR_IMPACT)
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
        # A disposal changes asset state, funding and depreciation together. The
        # generic voucher mirror must never undo only the GL leg of that source.
        if cmd.source_type in (EntityType.FIXED_ASSET_DISPOSAL.value,
                                EntityType.INTANGIBLE_ASSET_DISPOSAL.value):
            raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={
                "details": "资产处置必须以原业务完整更正；通用凭证冲红不会恢复资产及资金，现禁止单独冲红",
                "source_type": cmd.source_type,
                "source_id": cmd.source_id,
            })
        from services.tax_voucher_source import TAX_VOUCHER_SOURCES
        if cmd.source_type in TAX_VOUCHER_SOURCES:
            raise BusinessError(code=ErrorCode.RULE_VIOLATION, data={"details": "税申报凭证须由明确的原申报版本、原凭证与正式更正流程处理，不能通用红冲。"})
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

        _source,_table,original,actual_day=original_repair_source(cmd,db)
        if reversal_date is not None and reversal_date!=actual_day:
            raise BusinessError(code=ErrorCode.JOURNAL_REVERSAL_INVALID,data={"details":"实际红冲日与原件不一致"})

        move = reverse_journal(
            db, cmd.account_id, cmd.source_type, cmd.source_id,
            reversal_date=reversal_date, force=cmd.force,
        )
        if not move or move.reversed_entry_id!=original.id:
            raise BusinessError(code=ErrorCode.JOURNAL_REVERSAL_INVALID,data={"details":"未生成准确原凭证补冲"})

        return {
            "message": "凭证冲红成功",
            "source_model": cmd.source_type,
            "source_id": cmd.source_id,
            "reversal_move_id": move.id,
        }


# ═══════════════════════════════════════════════════════════
# 7. ReverseBankTransaction — 银行流水冲红命令
# ═══════════════════════════════════════════════════════════

def _reverse_bank_transaction_date(cmd, db):
    from services.bank_source import get_bank_transaction, original_bank_move

    tx = get_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
    if tx is None or tx.is_reversed:
        return None  # already completed reversal can be read again
    move = original_bank_move(db, tx)
    return tx.transaction_date_l1, move.date_l1 if move is not None else None


def _validate_bank_reverse(cmd, db):
    from services.bank_source import get_bank_transaction, require_bank_source_status, reject_linked
    tx = get_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id, lock=True)
    if tx is None:
        raise BusinessError(code=ErrorCode.CASH_FLOW_NOT_FOUND,
                            data={"transaction_id": cmd.bank_transaction_id})
    authority = require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value, "reversed"})
    if authority["status"] == "reversed" and (
        tx.source_type is not None or not tx.is_reversed or any(
            ref["entity_type"] != EntityType.BANK_ENTRY.value for ref in authority["source_refs"]
        )
    ):
        reject_linked(tx)
    return tx, authority


def _audit_bank_reverse(cmd, db, result):
    if result.get("is_reversed") is True:
        return ()  # exact existing mirror replay writes no new operation
    tx = db.query(models.BankTransaction).filter_by(
        account_id=cmd.account_id, id=cmd.bank_transaction_id).one()
    return (AuditRecord("reverse", "bank_transaction", tx.id,
                        f"冲红银行流水: {tx.transaction_type} {tx.amount_l1}"),)


@dataclass
class ReverseBankTransaction(Command):
    business_date_field = _reverse_bank_transaction_date
    period_closed_action = "红冲银行流水"
    """银行流水冲红命令

    包装 reversal_ops.reverse_bank_transaction 为统一 Command 入口。
    手录流水无凭证 → 镜像流水冲红（现金流净额归零）；利息/手续费有 BANK_ENTRY
    凭证 → 凭证+流水双冲（reverse_journal 无凭证时返回 None，不报错）。
    同时反向 BankTransaction 流水，原记录保留留审计。
    """
    bank_transaction_id: int = 0
    contract = CommandContract(
        validation=(ValidationCheck("canonical_bank_reverse_source", _validate_bank_reverse),),
        audit=_audit_bank_reverse, impact=BANK_REVERSE_IMPACT,
    )


@register(ReverseBankTransaction)
class ReverseBankTransactionHandler(CommandHandler):
    def handle(self, cmd: ReverseBankTransaction, db: Any) -> Any:
        from commands.reversal_ops import reverse_bank_transaction

        _, authority = _validate_bank_reverse(cmd, db)
        if authority["status"] == "reversed":
            # 幂等：重复冲红不报错、不再生成第二条镜像流水
            return {
                "message": "银行流水已冲红，未重复生成冲销流水",
                "bank_transaction_id": cmd.bank_transaction_id,
                "is_reversed": True,
            }

        result = reverse_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
        if not result:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "未取得实际资金冲红镜像，本次不确认成功"})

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
    contract = _MANUAL_CASH_DISABLED_CONTRACT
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


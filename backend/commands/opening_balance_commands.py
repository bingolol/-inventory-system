"""期初余额命令：创建与同一正式更正事务中的旧原件冲红。"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import models

from .base import Command, CommandHandler, dispatch, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_opening_create import (OPENING_CREATE_IMPACT, OPENING_REVERSE_IMPACT, opening_inputs, opening_dates, opening_lines, opening_exact_prior, old_opening_source)
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP
from account_codes import (
    BANK_DEPOSITS, INVENTORY_GOODS,
)
from operation_result import EntityType
from services.manual_cash_policy import require_manual_cash_writes_enabled
from commands.contract import IdempotencyDecl
from models import BankAccount, OpeningBalance, OpeningBalanceBankAllocation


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
    expected_current_ids: Any = None
    expected_preview_fingerprint: Any = None
    # 期初存货明细：[{product_id, quantity, unit_cost}]；给了明细就与 inventory_value 配对
    items: Any = None
    bank_items: Any = None
    contract=CommandContract(validation=(ValidationCheck("actual_opening_sources",opening_inputs),),
        idempotency=IdempotencyDecl(lambda cmd,db:(cmd.date,cmd.items,cmd.bank_items,tuple(getattr(cmd,k) for k in ("cash_balance","bank_balance","accounts_receivable","inventory_value","fixed_assets_original","accumulated_depreciation","intangible_assets_original","accumulated_amortization","accounts_payable",EntityType.TAX_PAYABLE.value,"long_term_borrowings","paid_in_capital","retained_earnings"))),"完整生效期初日期、各项实际原始数额及逐项来源一致"),
        audit=lambda cmd,db,result:(AuditRecord("create",EntityType.OPENING_BALANCE.value,result.id,getattr(result,"_opening_audit_summary",f"创建期初余额: {cmd.date}")),),
        impact=OPENING_CREATE_IMPACT)

    def replay_if_already_applied(self,db):
        if to_decimal(self.cash_balance):return None
        prior = opening_exact_prior(self,db)
        if prior is not None:
            # Exact CURRENT facts already exist. This is not proof of which
            # historical user/preview produced them, and no new write occurs.
            prior._opening_existing_fact_readback = True
        return prior


@reads(BankAccount.balance_l4)
def preview_opening_command(db, account_id, cmd):
    """HTTP/MCP share the same authorized read preview and cache comparison."""
    from services.opening_balance_rebuild import preview_opening_correction
    if cmd.account_id != account_id:
        raise BusinessError(code=ErrorCode.OPENING_BALANCE_PREVIEW_STALE)
    bank_accounts = db.query(BankAccount).filter_by(account_id=account_id).order_by(BankAccount.id).all()
    balances = {row.id: to_decimal(row.balance_l4).quantize(Q2, rounding=ROUND_HALF_UP) for row in bank_accounts}
    return preview_opening_correction(db, account_id, cmd, bank_accounts, balances)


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
            if cmd.expected_current_ids is not None or cmd.expected_preview_fingerprint is not None:
                raise BusinessError(code=ErrorCode.OPENING_BALANCE_PREVIEW_STALE)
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
            from services.opening_balance_rebuild import opening_correction_review
            actual_review = opening_correction_review(db, cmd.account_id, cmd, active_openings, item_plan, bank_plan)
            expected_ids = cmd.expected_current_ids
            if (not isinstance(expected_ids, (list, tuple))
                    or any(type(ident) is not int or ident <= 0 for ident in expected_ids)
                    or list(expected_ids) != actual_review["expected_current_ids"]
                    or cmd.expected_preview_fingerprint != actual_review["expected_preview_fingerprint"]):
                raise BusinessError(code=ErrorCode.OPENING_BALANCE_PREVIEW_STALE)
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

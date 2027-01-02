"""仅经原始资金冲销证据的通用凭证补冲命令。"""

from utils.dataclass_compat import dataclass
from typing import Any, Optional


from .base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_journal_repair import JOURNAL_REPAIR_IMPACT, original_repair_source
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.manual_cash_policy import require_manual_cash_writes_enabled


def _reverse_journal_date(cmd, db):
    """凭证冲红的实际入账日期：默认按原凭证日期纳入月结闸门。

    已冲红或找不到可冲原凭证时返回 None（原样重试由 Handler 幂等返回，不因后来
    月结被拒）；显式 reversal_date 时以它为准；force 语义与 reverse_journal 一致。
    """
    if cmd.reversal_date:
        return cmd.reversal_date
    from services.voucher_derivation import find_reversible_original_move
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
         audit=lambda cmd,db,result: (AuditRecord("reverse",cmd.source_type,cmd.source_id,f"冲红凭证：资金已完整冲销，仅补冲原凭证 → move#{result['reversal_move_id']}"),),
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

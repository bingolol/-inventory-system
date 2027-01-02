"""银行流水事实：登记、认领利息手续费及实际银行收支。"""
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Optional
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_bank import BANK_REGISTRATION_IMPACT, BANK_POSTING_IMPACT
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode
from enums import BankEntryKind, FlowBusinessKind
from finance_integration import post_bank_fee_journal
from operation_result import EntityType, OperationResult, OperationType
from schemas.bank import BankTransactionCreate, BankTransactionRecognize, BankTransactionOut
from services.bank_transaction_projection import transaction_payload
from services.bank_action_source import require_bank_entry_account, require_bank_entry_kind, require_bank_recognition_source, require_new_bank_entry_source, resolve_bank_slip
from utils import _d



def _validate_bank_registration(cmd, db):
    if cmd.data is None:
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "data", "field_label": "实际银行回单事实"})
    BankEngine(db, cmd.account_id).require_account(cmd.data.bank_account_id, lock=True)
    resolve_bank_slip(db, cmd.account_id, cmd.data)


def _audit_bank_registration(cmd, db, result):
    return (AuditRecord("create", "bank_transaction", result.id,
                        f"录入银行流水: {result.transaction_type} {result.amount}"),)


def _audit_bank_registration_replay(cmd, db, result):
    return (AuditRecord("create", "bank_transaction", result.id,
                        f"银行流水 #{result.id} 幂等重放：同请求号已落流水，返回首次结果，未重复落库"),)


@dataclass
class CreateBankTransaction(Command):
    business_date_field = "data.transaction_date"  # 手录流水改变账内银行余额；对账原件导入另走 ImportBankStatement
    data: Optional[BankTransactionCreate] = None

    contract = CommandContract(
        impact=BANK_REGISTRATION_IMPACT,
        validation=(ValidationCheck("owned_bank_registration", _validate_bank_registration),),
        idempotency=IdempotencyDecl(
            key="data.client_request_id_l1",
            source="银行流水输入契约的 client_request_id_l1：同账本同号只落一笔，"
                   "同号换内容按重复提交拒绝"),
        audit=_audit_bank_registration,
        replay_audit=_audit_bank_registration_replay,
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """同账本内同 client_request_id_l1 已落流水时返回首次结果（幂等重放，#306）。

        派发器在月结闸门之前调用；handler 内保留同一段判定，使直接实例化
        Handler 的调用路径（不经过 dispatch）行为不变。
        """
        return _replay_bank_txn(db, self.account_id, self.data, operator=self.operator)


def _replay_bank_txn(db: Any, account_id: int, data: Optional[BankTransactionCreate],
                     operator: str = "") -> Any:
    """只读原次回执；统一 dispatcher 负责正式重放的审计。"""
    existing = resolve_bank_slip(db, account_id, data) if data is not None else None
    if existing is None:
        return None
    # 重放响应与首次创建走同一个读侧装配入口（#333）：余额四字段不在 ORM 行上，
    # 直接 model_validate 行对象会缺 balance_after/balance_status 等必填字段；
    # 同键重放也必须与首次创建逐字节一致（同幂等键两次响应相同）。
    return BankTransactionOut.model_validate(
        transaction_payload(db, account_id, existing))

@register(CreateBankTransaction)
class CreateBankTransactionHandler(CommandHandler):
    # BankTransaction 字段实际由 BankEngine.record_transaction 写入，
    # 已在 engine_bank.py 声明 @writes；Handler 仅做编排，不再重复声明。
    def handle(self, cmd: CreateBankTransaction, db: Any) -> Any:
        data = cmd.data
        # ── 幂等键：同账本内同 client_request_id_l1 只落一条，重试返回首次结果（#306）──
        # 派发器在闸门前已调过 cmd.replay_if_already_applied；这里再判一次，
        # 使直接实例化 Handler 的路径（不经过 dispatch）行为不变。
        replayed = _replay_bank_txn(db, cmd.account_id, data, operator=cmd.operator)
        if replayed is not None:
            return replayed

        transaction = BankEngine(db, cmd.account_id).record_transaction(
            bank_account_id=data.bank_account_id,
            transaction_type=data.transaction_type,
            amount=data.amount,
            transaction_date=datetime.combine(data.transaction_date, time.min),
            description=data.description,
            reference_no=data.reference_no,
            # 手动银行流水（无关联单据、无对方科目）按经营收付口径派生（#216）；
            # 投资/筹资类现金流应经关联单据路径（固定资产购置、借款）录入
            business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
            client_request_id_l1=(data.client_request_id_l1 or "").strip() or None,
        )


        db.refresh(transaction)
        return BankTransactionOut.model_validate(
            transaction_payload(db, cmd.account_id, transaction))


def _recognition_date(cmd, db):
    tx, _, existing_move = require_bank_recognition_source(
        db, cmd.account_id, cmd.bank_transaction_id, cmd.data.entry_type if cmd.data else "", lock=False,
    )
    # 已确认的原凭证重读并不重新过账，即使之后月结也可读取。
    return tx.transaction_date_l1 if existing_move is None else None


def _validate_recognized_bank_source(cmd, db):
    require_bank_recognition_source(
        db, cmd.account_id, cmd.bank_transaction_id, cmd.data.entry_type if cmd.data else "", lock=True,
    )


def _audit_bank_recognition(cmd, db, result):
    data = result["data"]
    detail = result["summary"]
    if data["basis"]:
        detail += f"；依据: {data['basis']}"
    if data["note"]:
        detail += f"；说明: {data['note']}"
    return (AuditRecord("create", EntityType.BANK_FEE_ENTRY.value, data["move_id"], detail,
                        business_source={"model": EntityType.BANK_ENTRY.value,
                                         "source_id": data["bank_transaction_id"]}),)


@dataclass
class RecognizeBankTransaction(Command):
    business_date_field = _recognition_date
    period_closed_action = "确认银行流水凭证"
    """确认已有银行流水的业务性质并生成利息/手续费凭证。

    流水是已发生的银行事实：只补总账侧凭证（post_bank_fee_journal），不新建流水、
    不改银行余额、不回写流水行（immutable 触发器拦 UPDATE，已识别状态由凭证侧
    存在性表达）；金额、日期、银行账户、方向一律取流水真相源，请求不可传入。
    凭证 source_type='bank_entry'（语义=「来源是一条银行流水」）+ source_id=流水id，
    与 CreateBankEntry 落的凭证同键同义：已有凭证时幂等返回原凭证，不再新记账；
    account_moves 部分唯一索引 uq_account_moves_bank_entry_active 做 DB 层兜底。
    """
    bank_transaction_id: int = 0
    data: Optional[BankTransactionRecognize] = None

    contract = CommandContract(
        validation=(ValidationCheck("canonical_bank_source", _validate_recognized_bank_source),),
        audit=_audit_bank_recognition,
        impact=BANK_POSTING_IMPACT,
    )

@register(RecognizeBankTransaction)
class RecognizeBankTransactionHandler(CommandHandler):
    # AccountMove 由 post_bank_fee_journal / post_journal 写入；Handler 仅编排校验与幂等。
    def handle(self, cmd: RecognizeBankTransaction, db: Any) -> Any:
        tx, _, existing_move = require_bank_recognition_source(
            db, cmd.account_id, cmd.bank_transaction_id, cmd.data.entry_type if cmd.data else "", lock=True,
        )
        kind = cmd.data.entry_type
        is_interest = kind == BankEntryKind.INTEREST_INCOME
        amount = _d(tx.amount_l1)
        direction = "in" if is_interest else "out"
        move_date = tx.transaction_date_l1.date().isoformat()

        # 只生成凭证：不得再调 BankEngine.record_transaction（会重复增加银行收支）。
        # post_journal 内置同键幂等（已有正向凭证直接返回），唯一索引兜并发窗口。
        move = existing_move
        if move is None:
            move = post_bank_fee_journal(
                db, cmd.account_id, amount, direction, move_date,
                EntityType.BANK_ENTRY.value, tx.id,
            )

        kind_label = "利息收入" if is_interest else "手续费"
        summary = f"银行流水 #{tx.id} 已确认{kind_label}并生成凭证 {move.name}"
        if existing_move is not None:
            summary += "（幂等返回原凭证，未重复记账）"
        basis = cmd.data.basis if cmd.data else ""
        note = cmd.data.note if cmd.data else ""

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.BANK_FEE_ENTRY,
            entity_id=move.id,
            summary=summary,
            ai_hint="利息/手续费凭证已生成，银行流水与银行余额原样未动（未新建银行收支）；"
                    "金额、日期、方向取自流水真相源。",
            changes={},
            data={
                "bank_transaction_id": tx.id,
                "move_id": move.id,
                "voucher_name": move.name,
                "entry_type": kind,
                "amount": float(amount),
                "date": move_date,
                "direction": direction,
                "idempotent": existing_move is not None,
                "basis": basis,
                "note": note,
            },
            success=True).to_dict()


def _validate_new_bank_entry(cmd, db):
    require_new_bank_entry_source(db, cmd.account_id, cmd.entry_type, cmd.bank_account_id, lock=True)


def _audit_new_bank_entry(cmd, db, result):
    label = "利息收入" if cmd.entry_type == BankEntryKind.INTEREST_INCOME else "手续费"
    return (AuditRecord("create", EntityType.BANK_ENTRY.value, result["entity_id"],
                        f"{label}: {cmd.amount}", business_source={"model": EntityType.BANK_ENTRY.value}),)


@dataclass
class CreateBankEntry(Command):
    business_date_field = "transaction_date"
    entry_type: str = ""           # "interest_income" | "bank_fee"
    amount: float = 0.0
    transaction_date: str = ""     # YYYY-MM-DD
    description: str = ""
    bank_account_id: Optional[int] = None  # Must be explicitly provided for a new bank entry.

    contract = CommandContract(
        validation=(ValidationCheck("explicit_bank_entry_source", _validate_new_bank_entry),),
        audit=_audit_new_bank_entry,
        impact=BANK_POSTING_IMPACT,
    )

@register(CreateBankEntry)
class CreateBankEntryHandler(CommandHandler):
    # BankTransaction 由 BankEngine.record_transaction 写入；
    # AccountMove 由 post_bank_fee_journal / post_journal 写入；Handler 仅编排。
    def handle(self, cmd: CreateBankEntry, db: Any) -> Any:
        require_bank_entry_kind(cmd.entry_type)

        amt = _d(cmd.amount)
        direction = "in" if cmd.entry_type == "interest_income" else "out"

        bank_account_id = require_bank_entry_account(db, cmd.account_id, cmd.bank_account_id, lock=False).id

        try:
            transaction_date = datetime.strptime(cmd.transaction_date, "%Y-%m-%d")
        except ValueError:
            transaction_date = datetime.fromisoformat(cmd.transaction_date)
        tx = BankEngine(db, cmd.account_id).record_transaction(
            bank_account_id=bank_account_id,
            transaction_type="inflow" if direction == "in" else "outflow",
            amount=amt,
            transaction_date=transaction_date,
            description=cmd.description or cmd.entry_type,
            business_kind=FlowBusinessKind.BANK_FEE_INTEREST,
        )

        post_bank_fee_journal(
            db, cmd.account_id, amt, direction, transaction_date.date(),
            EntityType.BANK_ENTRY.value, tx.id,
        )

        entry_label = "利息收入" if cmd.entry_type == "interest_income" else "手续费"

        changes = {"cash": {"amount": f"+{cmd.amount}" if direction == "in" else f"-{cmd.amount}"}}

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.BANK_ENTRY,
            entity_id=tx.id,
            summary=f"{entry_label}录入成功，金额 {cmd.amount}",
            ai_hint=f"{entry_label}已录入，银行存款余额已更新。",
            changes=changes,data={}, success=True).to_dict()

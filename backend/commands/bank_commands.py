"""银行账户 / 银行流水 / 银行对账杂项 Command + Handler

原 routers/bank_accounts.py、routers/bank_transactions.py、routers/bank_reconcile.py
中的直接写端点下沉到本模块，router 只负责 HTTP 解析 + dispatch。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import (
    AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck,
)
from crud.base import log_op
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode, NO_BANK_ACCOUNT_MSG, legal_values_text
from enums import BANK_ENTRY_KIND_VALUES, BankEntryKind, FlowBusinessKind, TransactionType
from finance_integration import post_bank_fee_journal
from lineage import writes
from models import BankAccount, BankTransaction, BankTransactionClassification
from models_finance import AccountMove
from operation_result import EntityType, OperationResult, OperationType
from schemas.bank import (
    BankAccountCreate,
    BankAccountUpdate,
    BankTransactionClassify,
    BankTransactionCreate,
    BankTransactionRecognize,
    BankAccountOut,
    BankTransactionOut,
)
from policy.business_date import as_local_datetime
from services.bank_balance import transaction_payload
from utils import _d
from utils.price import ROUND_HALF_UP


# ═══════════════════════════════════════════════════════════
# BankAccount Commands
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    data: Optional[BankAccountCreate] = None


def check_bank_registration(db, account_id, data, *, check_repeat: bool):
    """预演只查已选账本；正式创建时再核，原网页开户流程不增加重名限制。"""
    if data.balance is not None and data.balance > 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "开户时不支持直接录入期初余额。请先创建银行账户（余额为0），"
                    "再通过「期初余额」功能录入银行存款期初，系统会自动过账到总账 1002 科目。"},
            ai_instruction="STOP_RETRYING. 期初余额必须走 OpeningBalance 流程，不能在开户时直接录入。"
        )

    if check_repeat:
        match = db.query(BankAccount.id).filter(
            BankAccount.account_id == account_id,
            BankAccount.bank_name == data.bank_name,
            BankAccount.account_number == data.account_number,
        ).order_by(BankAccount.id).limit(2).all()
        if match:
            message = ("当前账本已有同银行同账号的账户，请先核对已有账户，不要重复建档。"
                       if len(match) == 1 else "当前账本有多个相同银行账户，请先核对；不自动选择。")
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"details": message, "bank_account_id": match[0].id if len(match) == 1 else None},
                ai_instruction="STOP_RETRYING. 用 list_bank_accounts 只读核对，不重发建档；若是批量，本次整批未新增。",
            )


@register(CreateBankAccount)
class CreateBankAccountHandler(CommandHandler):
    @writes(BankAccount.balance_l4)
    def handle(self, cmd: CreateBankAccount, db: Any) -> Any:
        import models as _models

        data = cmd.data
        if cmd.operator == "ai":
            # 同一明确账户被单独或随批量建档重发时，在原主数据事务内复核。
            from uow import begin_immediate
            begin_immediate(db)
        check_bank_registration(db, cmd.account_id, data, check_repeat=cmd.operator == "ai")

        # 期初银行余额只归属首个银行账户：开户前先数一次，第二个及以后的账户从 0 起
        is_first_bank_account = db.query(BankAccount).filter(
            BankAccount.account_id == cmd.account_id,
        ).count() == 0

        bank_account = BankAccount(
            account_id=cmd.account_id,
            bank_name=data.bank_name,
            account_number=data.account_number,
            balance_l4=Decimal('0'),
            description=data.description
        )
        db.add(bank_account)
        db.flush()

        # 反向同步：若账本已有期初余额中的 bank_balance 但此前无银行账户导致未同步。
        # 已有账户时不能再同步一次，否则同一笔期初被记进两个账户，账户子账合计翻倍。
        latest_ob = None if not is_first_bank_account else db.query(_models.OpeningBalance).filter(
            _models.OpeningBalance.account_id == cmd.account_id,
        ).order_by(_models.OpeningBalance.date_l1.desc()).first()
        if latest_ob and latest_ob.bank_balance_l1 and latest_ob.bank_balance_l1 > 0:
            bank_account.balance_l4 = Decimal(str(latest_ob.bank_balance_l1)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        log_op(db, cmd.account_id, "create", "bank_account", bank_account.id,
               f"创建银行账户: {data.bank_name} {data.account_number}", operator=cmd.operator)

        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


@dataclass
class UpdateBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    bank_account_id: int = 0
    data: Optional[BankAccountUpdate] = None


@register(UpdateBankAccount)
class UpdateBankAccountHandler(CommandHandler):
    def handle(self, cmd: UpdateBankAccount, db: Any) -> Any:
        data = cmd.data
        bank_account = db.query(BankAccount).filter(
            BankAccount.id == cmd.bank_account_id,
            BankAccount.account_id == cmd.account_id,
        ).first()
        if not bank_account:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": cmd.bank_account_id})

        if data.bank_name is not None:
            bank_account.bank_name = data.bank_name
        if data.account_number is not None:
            bank_account.account_number = data.account_number
        if data.description is not None:
            bank_account.description = data.description

        db.flush()
        log_op(db, cmd.account_id, "update", "bank_account", bank_account.id,
               f"更新银行账户: {bank_account.bank_name}", operator=cmd.operator)

        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


@dataclass
class DeleteBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    bank_account_id: int = 0


@register(DeleteBankAccount)
class DeleteBankAccountHandler(CommandHandler):
    def handle(self, cmd: DeleteBankAccount, db: Any) -> Any:
        import models as _models

        bank_account = db.query(BankAccount).filter(
            BankAccount.id == cmd.bank_account_id,
            BankAccount.account_id == cmd.account_id,
        ).first()
        if not bank_account:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": cmd.bank_account_id})

        transactions_count = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == cmd.bank_account_id
        ).count()
        payments_count = db.query(_models.Payment).filter(
            _models.Payment.bank_account_id == cmd.bank_account_id
        ).count()
        receipts_count = db.query(_models.Receipt).filter(
            _models.Receipt.bank_account_id == cmd.bank_account_id
        ).count()

        if transactions_count + payments_count + receipts_count > 0:
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"details": f"该银行账户存在关联的银行流水({transactions_count})、付款({payments_count})、收款({receipts_count})记录，无法删除"},
                ai_instruction="STOP_RETRYING. 该银行账户有关联数据，无法删除。如需删除，请先清理关联的银行流水、付款、收款记录。"
            )

        log_op(db, cmd.account_id, "delete", "bank_account", bank_account.id,
               f"删除银行账户: {bank_account.bank_name}", operator=cmd.operator)
        db.delete(bank_account)
        db.flush()
        return {"message": "银行账户已删除"}


# ═══════════════════════════════════════════════════════════
# BankTransaction Commands
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不动拦截面
    data: Optional[BankTransactionCreate] = None

    contract = CommandContract(
        validation_waiver=(
            "流水入参的合法性（账户归属、日期、金额）由 BankEngine.record_transaction "
            "在写入时统一判定，重复一次会多查一遍账户；迁移方向是把引擎里的账户归属"
            "校验提成具名步骤。"),
        idempotency=IdempotencyDecl(
            key="data.client_request_id_l1",
            source="银行流水输入契约的 client_request_id_l1：同账本同号只落一笔，"
                   "同号换内容按重复提交拒绝"),
        audit_waiver=(
            "本批只立契约与幂等；流水的 log_op 仍在 handler 与重放装配里，"
            "文案迁移随审计一族另批进行。"),
    )

    def replay_if_already_applied(self, db: Any) -> Any:
        """同账本内同 client_request_id_l1 已落流水时返回首次结果（幂等重放，#306）。

        派发器在月结闸门之前调用；handler 内保留同一段判定，使直接实例化
        Handler 的调用路径（不经过 dispatch）行为不变。
        """
        return _replay_bank_txn(db, self.account_id, self.data, operator=self.operator)


def _already_recorded_bank_txn(db: Any, account_id: int, data: Optional[BankTransactionCreate]):
    """同账本内同幂等请求号已落流水时返回该行，否则 None。

    幂等判定的唯一实现：Command 的重放钩子与 handler 都调这里，不各写一份查询。
    键为空=调用方没带请求号，不参与重试判定（兼容旧行为，照 Expense.request_id 口径）。
    """
    if data is None:
        return None
    request_id = (data.client_request_id_l1 or "").strip() or None
    if not request_id:
        return None
    return db.query(BankTransaction).filter(
        BankTransaction.account_id == account_id,
        BankTransaction.client_request_id_l1 == request_id,
    ).first()


def _bank_txn_payload_matches(transaction: BankTransaction, data: BankTransactionCreate) -> bool:
    """同键重放只放行同一笔流水；键撞到不同内容按重复提交拒绝（照 Payment 口径）。

    日期按日历日比较（照 cash_commands._business_date）；reference_no 引擎侧
    strip 后落库，比较前同样 strip。
    """
    data_date = data.transaction_date.date() if hasattr(data.transaction_date, "date") else data.transaction_date
    tx_date = (transaction.transaction_date_l1.date()
               if transaction.transaction_date_l1 and hasattr(transaction.transaction_date_l1, "date")
               else transaction.transaction_date_l1)
    return (
        transaction.bank_account_id == data.bank_account_id
        and transaction.transaction_type == data.transaction_type
        and _d(transaction.amount_l1) == _d(data.amount)
        and tx_date == data_date
        and (transaction.description or "") == (data.description or "")
        and (transaction.reference_no or "") == (data.reference_no or "").strip()
    )


def resolve_bank_slip(db: Any, account_id: int, data: BankTransactionCreate):
    """只读查重。旧解析仅供核对已成功的同键请求，新记取本地日期。"""
    existing = _already_recorded_bank_txn(db, account_id, data)
    if existing is None:
        if not data.calendar_input:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": "transaction_date", "details": "请按回单填写日期 YYYY-MM-DD，不用纯数字。"},
                ai_instruction="STOP_RETRYING. 先核对原流水；别把纯数字当时间戳，别换号补录。",
            )
        return None
    when = data.transaction_date
    local = as_local_datetime(when) if data.calendar_input else when
    requested = data.model_copy(update={"transaction_date": local})
    # 旧版本直接丢掉时区；跨日时只有历史落库时间也相同才按原请求回读。
    old_exact = (
        when.tzinfo is not None and existing.transaction_date_l1 == when.replace(tzinfo=None)
        and _bank_txn_payload_matches(existing, data)
    )
    # 紧凑文本若按旧解析，不同的 YYYYMMDD 可能仅差一秒，不能只比错误日期的年月日。
    date_match = data.calendar_input and _bank_txn_payload_matches(existing, requested)
    if not old_exact and not date_match:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": f"银行流水幂等请求号已被另一笔流水使用（原流水 #{existing.id}）；"
                             "先核对原记录；改口不是新流水，不能换号重记",
                  "bank_transaction_id": existing.id,
                  "client_request_id_l1": (data.client_request_id_l1 or "").strip()},
            ai_instruction="STOP_RETRYING. 未改原记录；仅有确切另一笔流水时才另用新号。",
        )
    return existing


def _replay_bank_txn(db: Any, account_id: int, data: Optional[BankTransactionCreate],
                     operator: str = "") -> Any:
    """预演与正式共用同一组核验，只有正式重放才写原有审计记录。"""
    existing = resolve_bank_slip(db, account_id, data) if data is not None else None
    if existing is None:
        return None
    log_op(db, account_id, "create", "bank_transaction", existing.id,
           f"银行流水 #{existing.id} 幂等重放：同请求号已落流水，返回首次结果，未重复落库",
           operator=operator)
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
            transaction_date=as_local_datetime(data.transaction_date),
            description=data.description,
            reference_no=data.reference_no,
            # 手动银行流水（无关联单据、无对方科目）按经营收付口径派生（#216）；
            # 投资/筹资类现金流应经关联单据路径（固定资产购置、借款）录入
            business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
            client_request_id_l1=(data.client_request_id_l1 or "").strip() or None,
        )

        log_op(db, cmd.account_id, "create", "bank_transaction", transaction.id,
               f"录入银行流水: {data.transaction_type} {transaction.amount_l1}", operator=cmd.operator)

        db.refresh(transaction)
        return BankTransactionOut.model_validate(
            transaction_payload(db, cmd.account_id, transaction))


@dataclass
class RecognizeBankTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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


@register(RecognizeBankTransaction)
class RecognizeBankTransactionHandler(CommandHandler):
    # AccountMove 由 post_bank_fee_journal / post_journal 写入；Handler 仅编排校验与幂等。
    @staticmethod
    def resolve(cmd: RecognizeBankTransaction, db: Any, *, lock: bool):
        """预演与正式只认原流水；正式仍在自己的事务内加锁并重新核验。"""
        import models as _models

        kind = cmd.data.entry_type if cmd.data else ""
        if kind not in (BankEntryKind.INTEREST_INCOME, BankEntryKind.BANK_FEE):
            raise BusinessError(
                code=ErrorCode.BANK_ENTRY_KIND_INVALID,
                action_data={"options": list(BANK_ENTRY_KIND_VALUES)},
                data={"entry_type": kind,
                      "valid_values_text": legal_values_text(BANK_ENTRY_KIND_VALUES)},
            )

        query = db.query(BankTransaction).filter(
            BankTransaction.id == cmd.bank_transaction_id,
            BankTransaction.account_id == cmd.account_id,
        )
        if lock:
            query = query.with_for_update()
        tx = query.first()
        if not tx:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
                data={"bank_transaction_id": cmd.bank_transaction_id},
            )

        if tx.is_reversed:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_REVERSED,
                data={"bank_transaction_id": tx.id},
            )
        # 冲红以「存在指向本流水的镜像行」复核（reversal_ops 同口径，宁可多拒）
        if db.query(BankTransaction.id).filter(
            BankTransaction.account_id == cmd.account_id,
            BankTransaction.source_type == EntityType.REVERSAL.value,
            BankTransaction.source_id == tx.id,
        ).first():
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_REVERSED,
                data={"bank_transaction_id": tx.id},
            )

        # 方向一致性：利息收入只配流入、手续费只配流出（金额/方向从流水读取，不可倒选）
        is_interest = kind == BankEntryKind.INTEREST_INCOME
        actual_inflow = tx.transaction_type == TransactionType.INFLOW
        if is_interest != actual_inflow:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_DIRECTION_MISMATCH,
                data={
                    "bank_transaction_id": tx.id,
                    "actual_direction_label": "流入" if actual_inflow else "流出",
                    "kind_label": "利息收入" if is_interest else "手续费",
                    "expected_direction_label": "流入" if is_interest else "流出",
                },
            )

        if tx.source_type is not None:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_ALREADY_LINKED,
                data={"bank_transaction_id": tx.id},
            )
        # 待分配偿还不写流水来源两列（流水行不可 UPDATE），按「存在未冲销偿还关联」单查
        if db.query(_models.PersonalAdvanceRepayment.id).filter(
            _models.PersonalAdvanceRepayment.account_id == cmd.account_id,
            _models.PersonalAdvanceRepayment.bank_transaction_id == tx.id,
            _models.PersonalAdvanceRepayment.is_reversed == False,
        ).first():
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_ALREADY_LINKED,
                data={"bank_transaction_id": tx.id},
            )

        bank_account = db.query(_models.BankAccount).filter(
            _models.BankAccount.id == tx.bank_account_id,
            _models.BankAccount.account_id == cmd.account_id,
        ).first()
        if not bank_account:
            raise BusinessError(
                code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                data={"bank_account_id": tx.bank_account_id},
            )

        # 同键已有正向凭证（recognize 重复请求 / CreateBankEntry 已落凭证）→ 幂等返回
        existing_move = db.query(AccountMove).filter(
            AccountMove.source_type == EntityType.BANK_ENTRY.value,
            AccountMove.source_id == tx.id,
            AccountMove.is_reversal == False,
        ).first()

        return tx, bank_account, existing_move

    def handle(self, cmd: RecognizeBankTransaction, db: Any) -> Any:
        tx, _, existing_move = self.resolve(cmd, db, lock=True)
        kind = cmd.data.entry_type
        is_interest = kind == BankEntryKind.INTEREST_INCOME
        amount = _d(tx.amount_l1)
        direction = "in" if is_interest else "out"
        move_date = tx.transaction_date_l1.date().isoformat()

        # 只生成凭证：不得再调 BankEngine.record_transaction（会重复增加银行收支）。
        # post_journal 内置同键幂等（已有正向凭证直接返回），唯一索引兜并发窗口。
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
        audit_summary = summary
        if basis:
            audit_summary += f"；依据: {basis}"
        if note:
            audit_summary += f"；说明: {note}"
        log_op(db, cmd.account_id, "create", EntityType.BANK_FEE_ENTRY.value, move.id,
               audit_summary, operator=cmd.operator)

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


# ═══════════════════════════════════════════════════════════
# Bank Entry Commands（利息收入 / 手续费）
# ═══════════════════════════════════════════════════════════

@dataclass
class CreateBankEntry(Command):
    business_date_field = "transaction_date"
    entry_type: str = ""           # "interest_income" | "bank_fee"
    amount: float = 0.0
    transaction_date: str = ""     # YYYY-MM-DD
    description: str = ""
    bank_account_id: Optional[int] = None  # None 时使用首个银行账户（兼容 BR-9）


@register(CreateBankEntry)
class CreateBankEntryHandler(CommandHandler):
    # BankTransaction 由 BankEngine.record_transaction 写入；
    # AccountMove 由 post_bank_fee_journal / post_journal 写入；Handler 仅编排。
    def handle(self, cmd: CreateBankEntry, db: Any) -> Any:
        import models as _models

        if cmd.entry_type not in BANK_ENTRY_KIND_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"无效 entry_type: {cmd.entry_type}，仅支持 interest_income / bank_fee"}
            )

        amt = _d(cmd.amount)
        direction = "in" if cmd.entry_type == "interest_income" else "out"

        if cmd.bank_account_id is None:
            ba = db.query(_models.BankAccount).filter(
                _models.BankAccount.account_id == cmd.account_id,
            ).first()
            if not ba:
                raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                    message=NO_BANK_ACCOUNT_MSG)
            bank_account_id = ba.id
        else:
            bank_account_id = cmd.bank_account_id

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
        log_op(db, cmd.account_id, "create", EntityType.BANK_ENTRY.value, tx.id,
               f"{entry_label}: {cmd.amount}", operator=cmd.operator)

        changes = {"cash": {"amount": f"+{cmd.amount}" if direction == "in" else f"-{cmd.amount}"}}

        return OperationResult(
            operation=OperationType.CREATE,
            entity_type=EntityType.BANK_ENTRY,
            entity_id=tx.id,
            summary=f"{entry_label}录入成功，金额 {cmd.amount}",
            ai_hint=f"{entry_label}已录入，银行存款余额已更新。",
            changes=changes,data={}, success=True).to_dict()


# ═══════════════════════════════════════════════════════════
# 现金流量表分类认领
# ═══════════════════════════════════════════════════════════

def _classify_item_code(cmd) -> str:
    """认领项目码归一化：去空格转大写。归一化只在这里做，校验与写入共用。"""
    return (cmd.data.cash_flow_item_code or "").strip().upper() if cmd.data else ""


def _require_legal_cash_flow_item(cmd, db) -> None:
    """项目码必须在现金流量表法定清单内：报表行不是自由文本。"""
    from crud.finance.cash_flow_classifier import CF_LINE_MAP

    valid_codes = tuple(CF_LINE_MAP)
    if _classify_item_code(cmd) not in valid_codes:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"现金流量表项目码不合法，只能是：{legal_values_text(valid_codes)}"},
        )


def _load_transaction_for_classification(db: Any, account_id: int, tx_id: int):
    """取待认领的流水行并加锁；派发器的校验步骤与 handler 共用这一份查询。"""
    return db.query(BankTransaction).filter(
        BankTransaction.id == tx_id,
        BankTransaction.account_id == account_id,
    ).with_for_update().first()


def _require_classifiable_transaction(cmd, db) -> None:
    """流水必须存在且未冲红：已冲红的流水不再接受分类认领。"""
    tx = _load_transaction_for_classification(
        db, cmd.account_id, cmd.bank_transaction_id)
    if not tx:
        raise BusinessError(
            code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
            data={"bank_transaction_id": cmd.bank_transaction_id},
        )
    if tx.is_reversed:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "已冲红的流水不再接受分类认领"},
        )


@dataclass
class ClassifyBankTransaction(Command):
    """用户明确认领：这笔流水属于现金流量表的哪一行。

    现金流量表每一行都要求「这笔钱是什么」，而系统只认可回查的依据。没有依据
    的流水不会被猜进任何一行（见 `crud/finance/cash_flow_classifier`），而是留在
    待确认清单里——本命令就是认领动作。

    认领存在独立表 `bank_transaction_classifications`：流水表是账务事实真相源，
    有不可变触发器保护；「归哪一行」是判断不是事实，需要能改判并留审计轨迹。
    同一笔流水同时只有一条有效认领，改判时旧行置失效（不删，留痕）。
    """
    business_date_field = NO_BUSINESS_DATE
    bank_transaction_id: int = 0
    data: Optional[BankTransactionClassify] = None

    contract = CommandContract(
        validation=(
            ValidationCheck("cash_flow_item_code_legal", _require_legal_cash_flow_item),
            ValidationCheck("target_exists_and_not_reversed",
                            _require_classifiable_transaction),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="update",
                entity_type=EntityType.BANK_ENTRY.value,
                entity_id=cmd.bank_transaction_id,
                detail=(f"现金流分类认领: {_classify_item_code(cmd)}"
                        + (f"；依据：{cmd.data.basis.strip()}"
                           if cmd.data and (cmd.data.basis or "").strip() else "")),
                business_source={"model": EntityType.BANK_ENTRY.value},
            ),
        ),
    )


@register(ClassifyBankTransaction)
class ClassifyBankTransactionHandler(CommandHandler):
    @writes(BankTransactionClassification.cash_flow_item_code_l1)
    def handle(self, cmd: ClassifyBankTransaction, db: Any) -> Any:
        # 项目码合法性与「流水存在且未冲红」由声明单的两个具名步骤把关；
        # 这里只取归一化后的项目码与已加锁的流水行
        code = _classify_item_code(cmd)
        tx = _load_transaction_for_classification(
            db, cmd.account_id, cmd.bank_transaction_id)

        # 改判：旧认领置失效留痕，不删
        previous = db.query(BankTransactionClassification).filter(
            BankTransactionClassification.bank_transaction_id == tx.id,
            BankTransactionClassification.is_active == True,  # noqa: E712  SQL 布尔列
        ).all()
        for old in previous:
            if old.cash_flow_item_code_l1 == code:
                # 重复认领同一行：幂等返回，不产生第二条记录
                return OperationResult(
                    operation=OperationType.UPDATE,
                    entity_type=EntityType.BANK_ENTRY,
                    entity_id=tx.id,
                    summary=f"该流水已认领为 {code}，无需重复认领",
                    ai_hint="分类未变化。",
                    changes={}, data={"cash_flow_item_code": code}, success=True).to_dict()
            old.is_active = False
            old.revoked_at = datetime.now()
            old.revoked_reason = f"改判为 {code}"

        claim = BankTransactionClassification(
            account_id=cmd.account_id,
            bank_transaction_id=tx.id,
            cash_flow_item_code_l1=code,
            basis_l1=(cmd.data.basis or "").strip() if cmd.data else "",
            operator=cmd.operator,
            is_active=True,
        )
        db.add(claim)
        db.flush()

        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.BANK_ENTRY,
            entity_id=tx.id,
            summary=f"已认领为现金流量表 {code}",
            ai_hint="分类已生效，该流水从此有明确依据，不再出现在待确认清单。",
            changes={"cash_flow_item_code": code},
            data={"cash_flow_item_code": code}, success=True).to_dict()


def _load_active_classification(db: Any, account_id: int, tx_id: int):
    """取该流水当前生效的认领行并加锁；派发器校验步骤与 handler 共用这一份查询。"""
    return db.query(BankTransactionClassification).filter(
        BankTransactionClassification.bank_transaction_id == tx_id,
        BankTransactionClassification.account_id == account_id,
        BankTransactionClassification.is_active == True,  # noqa: E712  SQL 布尔列
    ).with_for_update().first()


def _require_active_classification(cmd, db) -> None:
    """没有生效认领就无需撤销：明确拒绝，不静默成功。"""
    if _load_active_classification(db, cmd.account_id, cmd.bank_transaction_id) is None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "该流水当前没有生效的分类认领，无需撤销"},
        )


@dataclass
class RevokeBankTransactionClassification(Command):
    """撤销认领：这笔流水重新回到待确认。

    撤销不删记录（留痕），只是把有效标记置假并记原因。撤销后该流水若没有
    其他明确依据，会重新出现在待确认清单里。
    """
    business_date_field = NO_BUSINESS_DATE
    bank_transaction_id: int = 0
    reason: str = ""

    contract = CommandContract(
        validation=(
            ValidationCheck("active_claim_exists", _require_active_classification),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="update",
                entity_type=EntityType.BANK_ENTRY.value,
                entity_id=cmd.bank_transaction_id,
                detail=(f"撤销现金流分类认领：{(cmd.reason or '用户撤销').strip()}"
                        "（认领行保留，仅置失效）"),
                business_source={"model": EntityType.BANK_ENTRY.value},
            ),
        ),
    )


@register(RevokeBankTransactionClassification)
class RevokeBankTransactionClassificationHandler(CommandHandler):
    def handle(self, cmd: RevokeBankTransactionClassification, db: Any) -> Any:
        # 「当前有没有生效认领」由声明单的 active_claim_exists 步骤把关
        claim = _load_active_classification(
            db, cmd.account_id, cmd.bank_transaction_id)

        claim.is_active = False
        claim.revoked_at = datetime.now()
        claim.revoked_reason = (cmd.reason or "用户撤销").strip()

        return OperationResult(
            operation=OperationType.UPDATE,
            entity_type=EntityType.BANK_ENTRY,
            entity_id=cmd.bank_transaction_id,
            summary="已撤销分类认领",
            ai_hint="该流水重新回到待确认，需要重新认领才会进报表。",
            changes={}, data={}, success=True).to_dict()

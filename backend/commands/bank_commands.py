"""银行账户 / 银行流水 / 银行对账杂项 Command + Handler

原 routers/bank_accounts.py、routers/bank_transactions.py、routers/bank_reconcile.py
中的直接写端点下沉到本模块，router 只负责 HTTP 解析 + dispatch。
"""

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Any, Optional

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import (
    AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck,
)
from commands.impact_bank import BANK_REGISTRATION_IMPACT, BANK_POSTING_IMPACT
from commands.impact_master_data import MASTER_DATA_IMPACT
from commands.impact_bank_classification import BANK_CLASSIFICATION_IMPACT, replay_claim
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode, legal_values_text
from enums import BANK_ENTRY_KIND_VALUES, BankEntryKind, FlowBusinessKind, TransactionType
from finance_integration import post_bank_fee_journal
from lineage import reads, writes
from models import BankAccount, BankTransaction, BankTransactionClassification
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
from services.bank_balance import transaction_payload
from services.bank_source import (get_bank_transaction, original_bank_move,
                                  require_bank_source_status, reject_linked)
from utils import _d


# ═══════════════════════════════════════════════════════════
# BankAccount Commands
# ═══════════════════════════════════════════════════════════

def _validate_create_bank_account(cmd, db):
    from uow import begin_immediate
    begin_immediate(db)
    check_bank_registration(db, cmd.account_id, cmd.data)


def _audit_create_bank_account(cmd, db, bank):
    return (AuditRecord("create", "bank_account", bank.id, f"创建银行账户: {bank.bank_name} {bank.account_number}"),)


@dataclass
class CreateBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 零开户，只主数据；实际分配另走Bind命令，不夹带入账
    contract = CommandContract(
        validation=(ValidationCheck("明确零开户、真实银行标识及账户核对", _validate_create_bank_account),),
        audit=_audit_create_bank_account, impact=MASTER_DATA_IMPACT,
    )
    data: Optional[BankAccountCreate] = None


def check_bank_registration(db, account_id, data):
    """HTTP/MCP共用实际银行身份核验；不同账号可同名，相同名称与账号不重录。"""
    from sqlalchemy import func

    if data is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "开户资料缺失"})
    if not isinstance(data.bank_name, str) or not data.bank_name.strip():
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "bank_name", "field_label": "实际开户银行名称"})
    if not isinstance(data.account_number, str) or not data.account_number.strip():
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "account_number", "field_label": "实际银行账号"})
    if data.opening_balance_id is not None:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "开户只登记零值银行账户。待分配原期初请先创建明确银行，再使用绑定期初银行分配功能，不重复过账。"},
        )
    if data.balance is None or _d(data.balance) != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "开户时不支持直接录入期初余额。请先创建银行账户（余额为0），"
                    "再通过「期初余额」功能录入银行存款期初，系统会自动过账到总账 1002 科目。"},
            ai_instruction="STOP_RETRYING. 期初余额必须走 OpeningBalance 流程，不能在开户时直接录入。"
        )

    match = db.query(BankAccount.id).filter(
        BankAccount.account_id == account_id,
        func.trim(BankAccount.bank_name) == data.bank_name.strip(),
        func.trim(BankAccount.account_number) == data.account_number.strip(),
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
        data = cmd.data
        bank_account = BankAccount(
            account_id=cmd.account_id, bank_name=data.bank_name,
            account_number=data.account_number, balance_l4=Decimal("0.00"),
            description=data.description,
        )
        db.add(bank_account)
        db.flush()
        # 开户不承接未明确分配的期初。单独绑定原期初时由Bind命令
        # 对实际原单、期间及总额明确授权并一次分配，不生成第二张凭证。
        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


def _owned_bank_master(cmd, db):
    bank = db.query(BankAccount).filter_by(id=cmd.bank_account_id,
                                          account_id=cmd.account_id).first()
    if bank is None:
        raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                            data={"bank_account_id": cmd.bank_account_id})
    return bank


def _validate_bank_master_update(cmd, db):
    bank = _owned_bank_master(cmd, db)
    new_name = bank.bank_name if cmd.data.bank_name is None else cmd.data.bank_name
    new_number = bank.account_number if cmd.data.account_number is None else cmd.data.account_number
    if (new_name, new_number) != (bank.bank_name, bank.account_number):
        duplicate = db.query(BankAccount.id).filter(
            BankAccount.account_id == cmd.account_id, BankAccount.id != bank.id,
            BankAccount.bank_name == new_name, BankAccount.account_number == new_number,
        ).first()
        if duplicate is not None:
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
                                data={"details": "当前账本已有同银行同账号的账户；请核对原始账户，不重复归属"})


def _audit_bank_master_update(cmd, db, result):
    return (AuditRecord("update", "bank_account", result.id, f"更新银行账户: {result.bank_name}"),)


def _audit_bank_master_delete(cmd, db, result):
    return (AuditRecord("delete", "bank_account", cmd.bank_account_id,
                        f"删除银行账户 #{cmd.bank_account_id}：原始引用、历史期初及余额保护均已通过"),)


@dataclass
class UpdateBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    bank_account_id: int = 0
    data: Optional[BankAccountUpdate] = None
    contract = CommandContract(
        validation=(ValidationCheck("owned_bank_master_update", _validate_bank_master_update),),
        audit=_audit_bank_master_update, impact=MASTER_DATA_IMPACT,
    )


@register(UpdateBankAccount)
class UpdateBankAccountHandler(CommandHandler):
    def handle(self, cmd: UpdateBankAccount, db: Any) -> Any:
        data = cmd.data
        _validate_bank_master_update(cmd, db)
        bank_account = _owned_bank_master(cmd, db)

        if data.bank_name is not None:
            bank_account.bank_name = data.bank_name
        if data.account_number is not None:
            bank_account.account_number = data.account_number
        if data.description is not None:
            bank_account.description = data.description

        db.flush()

        db.refresh(bank_account)
        return BankAccountOut.model_validate(bank_account)


@dataclass
class DeleteBankAccount(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    bank_account_id: int = 0
    contract = CommandContract(
        validation=(ValidationCheck("historical_bank_account_removability",
                                    lambda cmd, db: _validate_bank_master_delete(cmd, db)),),
        audit=_audit_bank_master_delete, impact=MASTER_DATA_IMPACT,
    )


@reads(BankAccount.balance_l4)  # 附加否定守卫：不计算、不回写余额
def _validate_bank_master_delete(cmd, db):
    import models as _models
    from models_bank import BankReconciliation, BankStatement
    from uow import begin_immediate

    # 来源核查与物理删除在同一个写事务，拒绝检查后新增业务引用。
    begin_immediate(db)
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
            ai_instruction="STOP_RETRYING. 该银行账户已有业务历史，保留原记录，不要先清理流水或单据再删除。"
        )

    # 即使账面为零，对账原件、调节历史或偿还记录仍是该账户的来源。
    # 按银行账户主键查全部引用；历史错属亦拒删，不披露他账明细。
    evidence_models = (_models.PersonalAdvanceRepayment, _models.OpeningBalanceBankAllocation, BankStatement, BankReconciliation)
    if any(db.query(model.id).filter(model.bank_account_id == bank_account.id).first() is not None
           for model in evidence_models):
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": "该银行账户存在对账或偿还历史依据，无法删除"},
            ai_instruction="STOP_RETRYING. 保留历史来源及银行账户；如需更正，请核对原始依据。"
        )

    # 既有期初口径将银行余额归于首户，但未记录逐户 opening_id。
    # 首户无流水也可能承载期初；不能把当前零余额当作未曾承接历史
    # 期初的证据。对无法排除的历史归属应保留、不能猜测。
    first_id = db.query(BankAccount.id).filter(
        BankAccount.account_id == cmd.account_id,
    ).order_by(BankAccount.id.asc()).first()
    if first_id is not None and first_id[0] == bank_account.id:
        openings = db.query(_models.OpeningBalance).filter(
            _models.OpeningBalance.account_id == cmd.account_id,
            _models.OpeningBalance.bank_balance_l1 != 0,
        ).all()
        from services.opening_bank_allocations import ALLOCATED, PENDING, read_allocations
        # 只有具有可信分户来源/明确待分配状态的新期初，才可排除该无引用空户。
        # 旧NULL保留既有历史风险守卫，不能猜分户。
        ambiguous = []
        for ob in openings:
            allocations = read_allocations(db, ob)
            if ob.bank_allocation_status == ALLOCATED and allocations:
                continue
            if ob.bank_allocation_status == PENDING and not allocations:
                continue
            ambiguous.append(ob)
        if any(ob.is_reversed is not True
               or bank_account.created_at is None
               or ob.updated_at is None
               or bank_account.created_at <= ob.updated_at
               for ob in ambiguous):
            raise BusinessError(
                code=ErrorCode.DUPLICATE_ENTRY,
                data={"details": "该首个银行账户承载或可能承载既有银行期初余额历史，无法删除"},
                ai_instruction="STOP_RETRYING. 核对账本期初余额及逐户来源；通过正式期初更正处理，不删除历史账户。"
            )


    # 独立保护有缺失来源的非零/未知派生余额，不以它替代上述历史检查。
    if bank_account.balance_l4 is None or _d(bank_account.balance_l4) != 0:
        raise BusinessError(
            code=ErrorCode.DUPLICATE_ENTRY,
            data={"details": "该银行账户余额非零或余额未知，无法删除"},
            ai_instruction="STOP_RETRYING. 先核对银行余额来源和总账；不通过删除记录消除余额。"
        )

    return bank_account


@register(DeleteBankAccount)
class DeleteBankAccountHandler(CommandHandler):
    def handle(self, cmd: DeleteBankAccount, db: Any) -> Any:
        bank_account = _validate_bank_master_delete(cmd, db)
        db.delete(bank_account)
        db.flush()
        return {"message": "银行账户已删除"}

# ═══════════════════════════════════════════════════════════
# BankTransaction Commands
# ═══════════════════════════════════════════════════════════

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


def _bank_txn_payload_matches(transaction: BankTransaction, data: BankTransactionCreate, *,
                              day=None) -> bool:
    """同键重放只放行同一笔流水；键撞到不同内容按重复提交拒绝（照 Payment 口径）。

    日期按日历日比较（照 cash_commands._business_date）；reference_no 引擎侧
    strip 后落库，比较前同样 strip。
    """
    data_date = day if day is not None else data.transaction_date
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
    legacy_wall = data.legacy_wall
    # 旧版本直接丢掉时区；跨日时只有历史落库时间也相同才按原请求回读。
    old_exact = (
        data.legacy_aware and legacy_wall is not None
        and existing.transaction_date_l1 == legacy_wall
        and _bank_txn_payload_matches(existing, data, day=legacy_wall.date())
    )
    # 紧凑文本若按旧解析，不同的 YYYYMMDD 可能仅差一秒，不能只比错误日期的年月日。
    date_match = data.calendar_input and _bank_txn_payload_matches(
        existing, data, day=data.transaction_date)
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
    tx, _, existing_move = RecognizeBankTransactionHandler.resolve(cmd, db, lock=False)
    # 已确认的原凭证重读并不重新过账，即使之后月结也可读取。
    return tx.transaction_date_l1 if existing_move is None else None


def _validate_recognized_bank_source(cmd, db):
    RecognizeBankTransactionHandler.resolve(cmd, db, lock=True)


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

        tx = get_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id, lock=lock)
        if not tx:
            raise BusinessError(
                code=ErrorCode.BANK_TRANSACTION_NOT_FOUND,
                data={"bank_transaction_id": cmd.bank_transaction_id},
            )
        authority = require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value})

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
        existing_move = original_bank_move(db, tx)
        if ((authority["status"] == "bank_entry") != (existing_move is not None)
                or (existing_move is not None and authority["voucher_id"] != existing_move.id)):
            reject_linked(tx)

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


# ═══════════════════════════════════════════════════════════
# Bank Entry Commands（利息收入 / 手续费）
# ═══════════════════════════════════════════════════════════

def _validate_new_bank_entry(cmd, db):
    if cmd.entry_type not in BANK_ENTRY_KIND_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"无效 entry_type: {cmd.entry_type}，仅支持 interest_income / bank_fee"},
        )
    if cmd.bank_account_id is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "bank_account_id", "field_label": "实际银行账户"},
            ai_instruction="STOP_RETRYING. 先核对原回单，不自动选取首户或记作现金。",
        )
    BankEngine(db, cmd.account_id).require_account(cmd.bank_account_id, lock=True)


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
        if cmd.entry_type not in BANK_ENTRY_KIND_VALUES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"无效 entry_type: {cmd.entry_type}，仅支持 interest_income / bank_fee"}
            )

        amt = _d(cmd.amount)
        direction = "in" if cmd.entry_type == "interest_income" else "out"

        if cmd.bank_account_id is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "bank_account_id", "field_label": "实际银行账户"},
                ai_instruction="STOP_RETRYING. 先核对原回单，不自动选取首户或记作现金。",
            )
        bank_account_id = BankEngine(db, cmd.account_id).require_account(cmd.bank_account_id).id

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
    require_bank_source_status(db, tx, {"unclaimed", EntityType.BANK_ENTRY.value, "linked_document", "unallocated_repayment"})


def _classification_date(cmd, db):
    tx = get_bank_transaction(db, cmd.account_id, cmd.bank_transaction_id)
    if tx is None:
        return None
    if isinstance(cmd, ClassifyBankTransaction):
        active = db.query(BankTransactionClassification).filter_by(
            account_id=cmd.account_id, bank_transaction_id=tx.id,
            cash_flow_item_code_l1=_classify_item_code(cmd), basis_l1=(cmd.data.basis or "").strip(), is_active=True).first()
        if active is not None:
            return None  # no change when claiming the very same code again
    return tx.transaction_date_l1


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
    business_date_field = _classification_date
    period_closed_action = "修改现金流量分类"
    bank_transaction_id: int = 0
    data: Optional[BankTransactionClassify] = None

    def replay_if_already_applied(self, db):
        return replay_claim(self, db)

    contract = CommandContract(
        idempotency=IdempotencyDecl(key="bank_transaction_id", source="实际当前流水分类代码与原依据完全相同"),
        impact=BANK_CLASSIFICATION_IMPACT,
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
            data={"cash_flow_item_code": code, "classification_id": claim.id}, success=True).to_dict()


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
    _require_classifiable_transaction(cmd, db)


@dataclass
class RevokeBankTransactionClassification(Command):
    """撤销认领：这笔流水重新回到待确认。

    撤销不删记录（留痕），只是把有效标记置假并记原因。撤销后该流水若没有
    其他明确依据，会重新出现在待确认清单里。
    """
    business_date_field = _classification_date
    period_closed_action = "撤销现金流量分类"
    bank_transaction_id: int = 0
    reason: str = ""

    contract = CommandContract(
        impact=BANK_CLASSIFICATION_IMPACT,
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
            changes={}, data={"classification_id": claim.id}, success=True).to_dict()

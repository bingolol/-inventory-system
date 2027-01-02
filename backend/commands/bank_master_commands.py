"""银行账户主档：开户、修改与受历史保护的删除。"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_master_data import MASTER_DATA_IMPACT
from errors import BusinessError, ErrorCode
from lineage import reads, writes
from models import BankAccount, BankTransaction
from schemas.bank import BankAccountCreate, BankAccountUpdate, BankAccountOut
from utils import _d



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

"""银行引擎 — BankTransaction 与 BankAccount.balance_l4 的唯一写入入口

BankTransaction 创建必须经 BankEngine.record_transaction()，禁止业务代码直接 new。
BankAccount.balance_l4 仅为缓存，财务真相源在 LedgerAccountBalance（科目 1002）。
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy.orm import Session
from models import BankAccount, BankTransaction
from enums import TransactionType, derive_flow_category
from errors import BusinessError, ErrorCode
from utils import _d
from lineage import writes, derives


class BankEngine:
    def __init__(self, db: Session, account_id: int):
        self.db = db
        self.account_id = account_id

    def require_account(self, bank_account_id: int, *, lock: bool = False) -> BankAccount:
        """查找当前账本的银行账户；写流水时才加锁。"""
        query = self.db.query(BankAccount).filter(
            BankAccount.id == bank_account_id,
            BankAccount.account_id == self.account_id,
        )
        if lock:
            query = query.with_for_update()
        account = query.first()
        if account is None:
            raise BusinessError(
                code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                data={"bank_account_id": bank_account_id},
            )
        return account

    @writes(BankTransaction.amount_l1)
    @writes(BankTransaction.flow_category_l2)
    @writes(BankTransaction.cash_flow_item_code_l2)
    @writes(BankTransaction.transaction_date_l1)
    @writes(BankTransaction.client_request_id_l1)
    @derives(BankTransaction.balance_after_l4, from_fields=[BankTransaction.amount_l1])
    @derives(BankAccount.balance_l4, from_fields=[BankTransaction.amount_l1])
    def record_transaction(
        self,
        bank_account_id: int,
        transaction_type: str,
        amount: Decimal,
        transaction_date: datetime,
        description: str = "",
        reference_no: str = "",
        business_kind: Optional[str] = None,
        flow_category: Optional[str] = None,
        cash_flow_item_code: Optional[str] = None,
        source_type: Optional[str] = None,
        source_id: Optional[int] = None,
        allow_overdraft: bool = False,
        client_request_id_l1: Optional[str] = None,
    ) -> BankTransaction:
        """银行流水唯一创建入口（含余额同步与透支校验）

        统一处理：
        1. 银行账户行锁（防并发）
        2. 余额计算与透支校验（红冲场景 allow_overdraft=True 跳过）
        3. BankTransaction 写入（真相源）
        4. BankAccount.balance_l4 同步（缓存派生）

        Args:
            transaction_type: "inflow" / "outflow"
            amount: 交易金额（正数）
            transaction_date: 业务日期
            business_kind: 现金流业务事实类型（enums.FlowBusinessKind 成员值），
                分类经 enums.derive_flow_category 派生（#216）；与 flow_category 二选一。
                flow_category_l2 保持 @writes：派生输入 business_kind 是调用方归集的
                业务事实（付款单来源/对方科目），非本表 _lN 后缀列，挂不上 @derives
            flow_category: 仅冲红镜像原流水时显式继承原记录的分类（reversal_ops），
                不得传新分类字面量；与 business_kind 二选一
            cash_flow_item_code: 现金流量表项目代码 CF01~CF19
            source_type: payment / receipt / personal_advance_repayment /
                        fixed_asset_disposal / reversal / bank_entry（对外字段名仍为 related_entity_type）
            source_id: 来源单据 ID
            allow_overdraft: 红冲场景允许透支（跨期资金回滚可能短期负值）
            client_request_id_l1: 调用方传的幂等请求号（#306）；空=不参与重试判定

        返回: BankTransaction（已 flush，可读 .id）
        """
        if (business_kind is None) == (flow_category is None):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "business_kind 与 flow_category 必须二选一传入："
                     "常规写入传 business_kind 由引擎派生分类；仅冲红继承原流水时传 flow_category"},
            )
        if business_kind is not None:
            flow_category = derive_flow_category(business_kind)
        bank_account = self.require_account(bank_account_id, lock=True)

        amount = _d(amount)
        reference_no = (reference_no or "").strip()
        if reference_no:
            # 数据库部分唯一索引兜底并发；这里给可读错误信封（哪个号、撞了哪条）
            active = self.db.query(BankTransaction).filter(
                BankTransaction.account_id == self.account_id,
                BankTransaction.bank_account_id == bank_account_id,
                BankTransaction.reference_no == reference_no,
                BankTransaction.is_reversed == False,
            ).first()
            if active is not None:
                raise BusinessError(
                    code=ErrorCode.BANK_TRANSACTION_DUPLICATE,
                    data={"reference_no": reference_no,
                          "transaction_id": active.id,
                          "bank_account_id": bank_account_id},
                )
        if transaction_type == TransactionType.INFLOW:
            new_balance = _d(bank_account.balance_l4) + amount
        else:
            new_balance = _d(bank_account.balance_l4) - amount
            if new_balance < 0 and not allow_overdraft:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": f"银行账户余额不足: 当前余额 {bank_account.balance_l4}，"
                        f"支出金额 {amount}，超额 {abs(new_balance)}"},
                    ai_instruction=(
                        f"STOP_RETRYING. 银行账户 {bank_account.bank_name} 余额仅 "
                        f"{bank_account.balance_l4}，不足以支出 {amount}。"
                        f"请减少金额或先充值。"
                    ),
                )

        tx = BankTransaction(
            account_id=self.account_id,
            bank_account_id=bank_account_id,
            transaction_type=transaction_type,
            amount_l1=amount,
            balance_after_l4=new_balance,
            transaction_date_l1=transaction_date,
            description=description,
            reference_no=reference_no,
            flow_category_l2=flow_category,
            cash_flow_item_code_l2=cash_flow_item_code,
            source_type=source_type,
            source_id=source_id,
            is_reversed=False,
            client_request_id_l1=(client_request_id_l1 or "").strip() or None,
        )
        self.db.add(tx)
        self.db.flush()
        bank_account.balance_l4 = new_balance
        return tx

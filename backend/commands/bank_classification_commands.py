"""现金流量表分类认领与撤销，不变更银行流水。"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.impact_bank_classification import BANK_CLASSIFICATION_IMPACT, replay_claim
from lineage import writes
from models import BankTransactionClassification
from operation_result import EntityType, OperationResult, OperationType
from schemas.bank import BankTransactionClassify
from services.bank_source import get_bank_transaction
from services.bank_classification_source import (
    _classify_item_code, _require_legal_cash_flow_item, _load_transaction_for_classification,
    _require_classifiable_transaction, _load_active_classification, _require_active_classification,
)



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
            BankTransactionClassification.account_id == cmd.account_id,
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

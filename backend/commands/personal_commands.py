"""个人流水 Command + Handler — 3 个命令覆盖个人流水全部写操作

每个命令交一张声明单（commands/contract.py）：校验是有序具名步骤，审计由
命令在生产现场组装结构化记录，`dispatch` 负责在同一事务里落库——Handler
不再自行调用 log_op，「写进去了但没有操作日志」不再是一条能跑通的路径。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import models
from enums import ENUM_LABELS, PERSONAL_EXPENSE_CATEGORIES, PERSONAL_INCOME_CATEGORIES
from errors import BusinessError, ErrorCode, legal_values_text
from lineage import writes

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import AuditRecord, CommandContract, ValidationCheck
from .impact_personal import PERSONAL_AUXILIARY_IMPACT

PERSONAL_TRANSACTION = "personal"
"""OperationLog 的实体类型：个人流水不是业务单据，与 image_utils 的业务类型
取值和日志页的实体标签同词，界面不必为它加第二份映射。"""


def _require_date(cmd, db) -> None:
    """业务日期必填（BR-21）：个人往来与垫付归集按它定属期，禁止用今天兜底。"""
    if not cmd.date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "个人流水日期不能为空，请提供业务发生日期"},
            ai_instruction="STOP_RETRYING. date 字段必填，请补充交易日期（格式 YYYY-MM-DD）。",
        )


def _load_active_transaction(cmd, db):
    """按（账本，id，未作废）取旧流水；取不到返回 None。"""
    return db.query(models.PersonalTransaction).filter(
        models.PersonalTransaction.account_id == cmd.account_id,
        models.PersonalTransaction.id == cmd.tx_id,
        models.PersonalTransaction.is_reversed == False,  # noqa: E712
    ).first()


def _require_active_transaction(cmd, db) -> None:
    """改/删前必须能取到未作废的原行：取不到就报找不到，不静默返回空。"""
    if _load_active_transaction(cmd, db) is None:
        raise BusinessError(
            code=ErrorCode.ORDER_NOT_FOUND,
            data={"order_type": "个人流水记录", "order_id": cmd.tx_id},
        )


def _require_category_in_direction(cmd, db) -> None:
    """分类必须属于当前收支方向的合法集合。

    改方向时也要核验实际会沿用的旧分类，不能把“餐饮支出”变成“餐饮收入”。
    未改方向且未改分类的旧记录仍可只改其他字段；新建保留原有未分类语义。
    """
    category = cmd.category
    direction = cmd.type
    if isinstance(cmd, UpdatePersonalTransaction):
        old = _load_active_transaction(cmd, db)
        direction = cmd.type if cmd.type is not None else old.type
        if not category:
            if direction == old.type:
                return
            if category is None:
                category = old.category
    elif not category:
        return
    allowed = (PERSONAL_INCOME_CATEGORIES if direction == "income"
               else PERSONAL_EXPENSE_CATEGORIES)
    if category in allowed:
        return
    raise BusinessError(
        code=ErrorCode.PERSONAL_CATEGORY_INVALID,
        action_data={"options": list(allowed)},
        data={
            "category": category,
            "type_label": ENUM_LABELS["personal_transaction_type"].get(direction, direction),
            "valid_values_text": legal_values_text(allowed),
        },
    )


# ═══════════════════════════════════════════════════════════
# 1. CreatePersonalTransaction — 创建个人流水
# ═══════════════════════════════════════════════════════════

@dataclass
class CreatePersonalTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 独立个人辅助流水真实日期由AUXILIARY影响合同核验；不改公司会计期间
    type: str = ""                # "income" or "expense"
    amount: float = 0.0
    category: str = ""
    description: str = ""
    image_url: str = ""
    date: str = ""                # YYYY-MM-DD（BR-21必填，禁止 datetime.now() 回退）

    contract = CommandContract(
        impact=PERSONAL_AUXILIARY_IMPACT,
        validation=(
            ValidationCheck("business_date_required", _require_date),
            ValidationCheck("category_in_direction", _require_category_in_direction),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="create",
                entity_type=PERSONAL_TRANSACTION,
                entity_id=result.id,
                detail=(f"创建个人流水: {result.type} {result.amount_l1}"
                        f"（{result.category}，{cmd.date}）"
                        + (f"；说明：{cmd.description}" if cmd.description else "")),
            ),
        ),
    )


@register(CreatePersonalTransaction)
class CreatePersonalTransactionHandler(CommandHandler):
    # 个人流水金额与业务日期在此录入：个人往来与垫付归集按它们定数与定属期
    @writes(models.PersonalTransaction.amount_l1)
    @writes(models.PersonalTransaction.date_l1)
    def handle(self, cmd: CreatePersonalTransaction, db: Any) -> Any:
        # 日期必填由声明单的 business_date_required 步骤把关；这里只做解析
        tx_date = datetime.strptime(cmd.date, "%Y-%m-%d")

        tx = models.PersonalTransaction(
            account_id=cmd.account_id,
            type=cmd.type,
            amount_l1=cmd.amount,
            category=cmd.category,
            description=cmd.description,
            image_url=cmd.image_url,
            date_l1=tx_date,
        )
        db.add(tx)
        db.flush()
        return tx


# ═══════════════════════════════════════════════════════════
# 2. UpdatePersonalTransaction — 更新个人流水
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdatePersonalTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 独立个人辅助流水真实日期由AUXILIARY影响合同核验；不改公司会计期间
    tx_id: int = 0
    type: Optional[str] = None
    amount: Optional[float] = None
    category: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    date: Optional[str] = None      # YYYY-MM-DD

    contract = CommandContract(
        impact=PERSONAL_AUXILIARY_IMPACT,
        validation=(
            ValidationCheck("target_exists", _require_active_transaction),
            ValidationCheck("category_in_direction", _require_category_in_direction),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="update",
                entity_type=PERSONAL_TRANSACTION,
                entity_id=result.id,
                detail=(f"更新个人流水：原流水 #{cmd.tx_id} 作废并重建为 #{result.id}"
                        f"（{result.type} {result.amount_l1}，{result.category}，"
                        f"{result.date_l1:%Y-%m-%d}）"),
                business_source={"model": PERSONAL_TRANSACTION,
                                 "replaces_id": cmd.tx_id},
            ),
        ),
    )


@register(UpdatePersonalTransaction)
class UpdatePersonalTransactionHandler(CommandHandler):
    # 更新按「旧流水作废 + 新流水重建」实现，金额与日期在新行上重新落列
    @writes(models.PersonalTransaction.amount_l1)
    @writes(models.PersonalTransaction.date_l1)
    def handle(self, cmd: UpdatePersonalTransaction, db: Any) -> Any:
        # 1. 查询旧流水（存在性已由声明单的 target_exists 步骤把关）
        old_tx = _load_active_transaction(cmd, db)

        # 2. 组装新值（旧值兜底）
        tx_date = datetime.strptime(cmd.date, "%Y-%m-%d") if cmd.date is not None else old_tx.date_l1
        new_type = cmd.type if cmd.type is not None else old_tx.type
        new_amount = cmd.amount if cmd.amount is not None else old_tx.amount_l1
        new_category = cmd.category if cmd.category is not None else old_tx.category
        new_description = cmd.description if cmd.description is not None else old_tx.description
        new_image_url = cmd.image_url if cmd.image_url is not None else old_tx.image_url

        # 3. 标记旧流水作废
        old_tx.is_reversed = True

        # 4. 创建新流水
        new_tx = models.PersonalTransaction(
            account_id=cmd.account_id,
            type=new_type,
            amount_l1=new_amount,
            category=new_category,
            description=new_description,
            image_url=new_image_url,
            date_l1=tx_date,
        )
        db.add(new_tx)
        db.flush()
        return new_tx


# ═══════════════════════════════════════════════════════════
# 3. DeletePersonalTransaction — 删除个人流水
# ═══════════════════════════════════════════════════════════

@dataclass
class DeletePersonalTransaction(Command):
    business_date_field = NO_BUSINESS_DATE  # 独立个人辅助流水真实日期由AUXILIARY影响合同核验；不改公司会计期间
    tx_id: int = 0

    contract = CommandContract(
        impact=PERSONAL_AUXILIARY_IMPACT,
        validation=(
            ValidationCheck("target_exists", _require_active_transaction),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="delete",
                entity_type=PERSONAL_TRANSACTION,
                entity_id=cmd.tx_id,
                detail=f"删除个人流水 #{cmd.tx_id}（标记作废，原行保留可回查）",
            ),
        ),
    )


@register(DeletePersonalTransaction)
class DeletePersonalTransactionHandler(CommandHandler):
    def handle(self, cmd: DeletePersonalTransaction, db: Any) -> bool:
        # 1. 查询流水（存在性已由声明单的 target_exists 步骤把关）
        tx = _load_active_transaction(cmd, db)

        # 2. 标记作废，保留审计轨迹
        tx.is_reversed = True
        db.flush()
        return True

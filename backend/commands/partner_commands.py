"""供应商 + 客户 Command + Handler — 3个通用命令覆盖伙伴管理全部写操作

Supplier 和 Customer 共享相同的 CRUD 模式，通过 partner_type 参数化区分。
"""

from dataclasses import dataclass
from typing import Any, Optional

import models
from sqlalchemy import func

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import AuditRecord, CommandContract, ValidationCheck
from .impact_master_data import MASTER_DATA_IMPACT
from errors import BusinessError, ErrorCode
from utils import normalize_business_key


def _normalize_tax_id(raw: Optional[str]) -> str:
    """税号归一化：NFKC、去所有空白、大写；空值视为未填。"""
    return normalize_business_key(raw)


def _tax_id_conflict(db: Any, model: Any, account_id: int, tax_id: str,
                     exclude_id: Optional[int] = None):
    if not tax_id:
        return None
    query = db.query(model).filter(
        model.account_id == account_id,
        model.tax_id == tax_id,
    )
    if exclude_id is not None:
        query = query.filter(model.id != exclude_id)
    return query.first()


def _name_conflict(db: Any, model: Any, account_id: int, name: str,
                   exclude_id: Optional[int] = None):
    normalized_name = (name or "").strip()
    if not normalized_name:
        return None
    query = db.query(model).filter(
        model.account_id == account_id,
        func.trim(model.name) == normalized_name,
    )
    if exclude_id is not None:
        query = query.filter(model.id != exclude_id)
    return query.first()



# ═══════════════════════════════════════════════════════════
# 伙伴类型配置
# ═══════════════════════════════════════════════════════════

PARTNER_CONFIG = {
    "supplier": {
        "model": models.Supplier,
        "id_field": "supplier_id",
        "constraint_model": models.PurchaseOrder,
        "constraint_fk": "supplier_id",
        "error_code": ErrorCode.SUPPLIER_HAS_ORDERS,
        "label": "供应商",
    },
    "customer": {
        "model": models.Customer,
        "id_field": "customer_id",
        "constraint_model": models.SaleOrder,
        "constraint_fk": "customer_id",
        "error_code": ErrorCode.CUSTOMER_HAS_ORDERS,
        "label": "客户",
    },
}


# ═══════════════════════════════════════════════════════════
# 1. CreatePartner — 创建伙伴
# ═══════════════════════════════════════════════════════════

def _validate_create_partner(cmd, db):
    from schemas.common import reject_blank_name
    from uow import begin_immediate

    begin_immediate(db)
    if cmd.partner_type not in PARTNER_CONFIG or not isinstance(cmd.name, str):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "伙伴类型必须为客户或供应商，名称必须是文本"})
    reject_blank_name(cmd.name)
    cfg = PARTNER_CONFIG[cmd.partner_type]
    model = cfg["model"]
    label = cfg["label"]
    tax_id = _normalize_tax_id(cmd.tax_id)

    tax_conflict = _tax_id_conflict(db, model, cmd.account_id, tax_id)
    if tax_conflict:
        raise BusinessError(
            code=ErrorCode.PARTNER_TAX_ID_DUPLICATE,
            data={"field": "tax_id", "tax_id": tax_id, "label": label,
                  "partner_id": tax_conflict.id, "name": tax_conflict.name,
                  "account_id": cmd.account_id},
        )

    if not cmd.confirm_duplicate_name:
        name_conflict = _name_conflict(db, model, cmd.account_id, cmd.name)
        if name_conflict:
            raise BusinessError(
                code=ErrorCode.PARTNER_NAME_SUSPECTED_DUPLICATE,
                data={"field": "name", "label": label, "name": cmd.name.strip(),
                      "partner_id": name_conflict.id, "account_id": cmd.account_id},
            )
    cmd._validated_tax_id = tax_id


def _audit_create_partner(cmd, db, entity):
    return (AuditRecord("create", cmd.partner_type, entity.id,
                        f"创建{PARTNER_CONFIG[cmd.partner_type]['label']}: {entity.name}"),)


@dataclass
class CreatePartner(Command):
    business_date_field = NO_BUSINESS_DATE  # 仅客户/供应商主数据，无财务写入
    contract = CommandContract(
        validation=(ValidationCheck("真实名称、税号唯一、重名显式确认", _validate_create_partner),),
        audit=_audit_create_partner, impact=MASTER_DATA_IMPACT,
    )
    partner_type: str = ""
    name: str = ""
    tax_id: str = ""
    contact: str = ""
    phone: str = ""
    address: str = ""
    notes: str = ""
    # 名称不唯一；重名时先返回疑似重复，用户确认后带此标记继续创建
    confirm_duplicate_name: bool = False


@register(CreatePartner)
class CreatePartnerHandler(CommandHandler):
    def handle(self, cmd: CreatePartner, db: Any) -> Any:
        model = PARTNER_CONFIG[cmd.partner_type]["model"]
        tax_id = cmd._validated_tax_id
        entity = model(
            account_id=cmd.account_id,
            name=cmd.name,
            tax_id=tax_id,
            contact=cmd.contact,
            phone=cmd.phone,
            address=cmd.address,
            notes=cmd.notes,
        )
        db.add(entity)
        db.flush()
        return entity


# ═══════════════════════════════════════════════════════════
# 2. UpdatePartner — 更新伙伴
# ═══════════════════════════════════════════════════════════

def _validate_partner_identity(cmd, db):
    if cmd.partner_type not in PARTNER_CONFIG:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "必须提供真实客户/供应商类型"})
    if getattr(cmd, "name", None) is not None and not cmd.name.strip():
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "name", "field_label": "实际往来对象名称"})


def _audit_update_partner(cmd, db, entity):
    return (AuditRecord("update", cmd.partner_type, entity.id, f"更新往来单位: {entity.name}"),) if entity else ()


def _audit_delete_partner(cmd, db, result):
    return (AuditRecord("delete", cmd.partner_type, cmd.partner_id, "删除从未发生业务的空往来单位"),) if result else ()


@dataclass
class UpdatePartner(Command):
    contract = CommandContract(validation=(ValidationCheck("真实往来类型及非空名称", _validate_partner_identity),),
                               audit=_audit_update_partner, impact=MASTER_DATA_IMPACT)
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    partner_type: str = ""
    partner_id: int = 0
    name: Optional[str] = None
    tax_id: Optional[str] = None
    contact: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None


@register(UpdatePartner)
class UpdatePartnerHandler(CommandHandler):
    def handle(self, cmd: UpdatePartner, db: Any) -> Any:
        cfg = PARTNER_CONFIG[cmd.partner_type]
        entity = db.query(cfg["model"]).filter(
            cfg["model"].account_id == cmd.account_id,
            cfg["model"].id == cmd.partner_id,
        ).first()
        if not entity:
            return None

        if cmd.tax_id is not None:
            tax_id = _normalize_tax_id(cmd.tax_id)
            tax_conflict = _tax_id_conflict(db, cfg["model"], cmd.account_id, tax_id,
                                            exclude_id=entity.id)
            if tax_conflict:
                raise BusinessError(
                    code=ErrorCode.PARTNER_TAX_ID_DUPLICATE,
                    data={"field": "tax_id", "tax_id": tax_id, "label": cfg["label"],
                          "partner_id": tax_conflict.id, "name": tax_conflict.name,
                          "account_id": cmd.account_id},
                )
            entity.tax_id = tax_id

        updates = {
            'name': cmd.name,
            'contact': cmd.contact,
            'phone': cmd.phone,
            'address': cmd.address,
            'notes': cmd.notes,
        }
        for k, v in updates.items():
            if v is not None:
                setattr(entity, k, v)

        db.flush()
        return entity


# ═══════════════════════════════════════════════════════════
# 3. DeletePartner — 删除伙伴（含业务约束校验）
# ═══════════════════════════════════════════════════════════

@dataclass
class DeletePartner(Command):
    contract = CommandContract(validation=(ValidationCheck("真实往来类型", _validate_partner_identity),),
                               audit=_audit_delete_partner, impact=MASTER_DATA_IMPACT)
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    partner_type: str = ""
    partner_id: int = 0


@register(DeletePartner)
class DeletePartnerHandler(CommandHandler):
    def handle(self, cmd: DeletePartner, db: Any) -> bool:
        cfg = PARTNER_CONFIG[cmd.partner_type]
        entity = db.query(cfg["model"]).filter(
            cfg["model"].account_id == cmd.account_id,
            cfg["model"].id == cmd.partner_id,
        ).first()
        if not entity:
            return False

        fk_col = getattr(cfg["constraint_model"], cfg["constraint_fk"])
        count = db.query(cfg["constraint_model"]).filter(
            fk_col == cmd.partner_id,
            cfg["constraint_model"].account_id == cmd.account_id,
        ).count()
        if count > 0:
            raise BusinessError(code=cfg["error_code"], data={"order_count": count})

        # Current zero/net balance does not establish no historical use.
        from models_finance import AccountMoveLine, BadDebt, SaleReturn, PurchaseReturn, PurchaseEstimate
        linked = [(cfg["constraint_model"], cfg["constraint_fk"])]
        linked.extend([(SaleReturn, "customer_id")] if cmd.partner_type == "customer" else
                      [(PurchaseReturn, "supplier_id"), (PurchaseEstimate, "supplier_id")])
        history = any(db.query(model.id).filter(getattr(model, key) == entity.id).first() is not None
                      for model, key in linked)
        history = history or any(db.query(model.id).filter_by(partner_type=cmd.partner_type, partner_id=entity.id).first() is not None
                                 for model in (AccountMoveLine, BadDebt))
        if history:
            raise BusinessError(code=cfg["error_code"], data={"order_count": count,
                "details": "存在历史原单、退货、凭证或往来核销来源；不能删除"})
        db.delete(entity)
        db.flush()
        return True

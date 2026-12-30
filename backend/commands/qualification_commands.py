"""所属期小微资格事实 Command + Handler

资格事实行是所得税优惠判定的**依据**：一行决定「该属期算不算小型微利企业」，
进而决定税率与减免额。它写错不会报错，只会让税额安静地算错——所以三个入口动作
（新增 / 整行更新 / 删除）统一走命令层：同一处校验、同一处审计、不被 HTTP 与
MCP 各自复制一份。

删除额外进确认闸：行删掉之后，当时凭什么判「是小微」就再也查不回来了。
"""

from dataclasses import field
from typing import Any, Optional

import models
from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from commands.confirmation import ConfirmationDecl
from commands.contract import AuditRecord, CommandContract, ValidationCheck
from commands.impact_qualification import QUALIFICATION_IMPACT
from crud.finance.qualification import (
    create_qualification_fact,
    delete_qualification_fact,
    get_qualification_fact,
    update_qualification_fact,
    require_unsealed_qualification_period,
)
from errors import BusinessError, ErrorCode
from utils.dataclass_compat import dataclass

# 操作日志实体类型：与 Router / MCP 两侧历史取值保持一致，不新造名字
LOG_ENTITY_TYPE = "entity_qualification_fact"

# 资格事实行可写字段（与 schemas.qualification 的两个录入模型同源）。
# 命令收 changes 字典而不是 14 个扁平字段，但字典必须过这张白名单：
# pydantic 默认 extra="ignore"，字段名写错会被静默丢掉，等于什么都没改还回 200。
_FACT_FIELDS = frozenset({
    "caliber", "year", "quarter", "employee_count",
    "asset_input_value", "asset_input_unit", "asset_input_text",
    "industry_restricted", "industry_source", "small_micro_declared",
    "source_file", "source_location", "verify_status", "verify_note",
})

# 更新时逐列比对、写进审计的字段：金额类取入库后的元值，避免万元/元两种表述
# 在日志里看起来像变了而实际没变
_COMPARE_FIELDS = (
    "caliber", "year", "quarter", "employee_count", "total_assets_yuan",
    "industry_restricted", "small_micro_declared", "verify_status",
    "verify_note", "industry_source", "source_file", "source_location",
    "asset_input_text", "asset_input_unit",
)


def _period_text(year: int, quarter: Optional[int]) -> str:
    """所属期的人话表述：没有季度的是年度行（「2025年度」），有时说「2025Q2」。"""
    return f"{year}年度" if quarter is None else f"{year}Q{quarter}"


def _yuan(value):
    """资产元值的回执形态：None 保持 None，不折 0（缺值不是零资产）。"""
    return None if value is None else float(value)


def _schema_payload(cmd: Command):
    """命令 → 录入模型：取值域、值/单位成对、口径与季度匹配都由 schema 一处裁定。

    schema 里的业务规则（BusinessError）原样穿透；pydantic 自身的格式/类型错误
    统一翻译成 VALIDATION_ERROR，并把出错字段列出来，不让调用方猜。
    """
    from pydantic import ValidationError
    from schemas.qualification import QualificationFactCreate, QualificationFactUpdate

    model = (QualificationFactCreate if isinstance(cmd, CreateQualificationFact)
             else QualificationFactUpdate)
    try:
        return model(**dict(cmd.changes or {}))
    except ValidationError as error:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={
                "details": "资格事实行参数不完整或格式有误，请按字段说明补齐",
                "fields": [{"field": ".".join(str(part) for part in item["loc"]),
                            "type": item["type"]} for item in error.errors()],
            },
            ai_instruction=(
                "STOP_RETRYING. 按 fields 指出的字段补齐或改正；"
                "资产金额与单位（元/万元）必须成对传入，年度口径不带季度。"),
        ) from None


# ── 校验步骤 ──

def _require_fields_known(cmd, db):
    unknown = sorted(set(cmd.changes or {}) - _FACT_FIELDS)
    if unknown:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={
                "details": f"资格事实行没有这些字段：{'、'.join(unknown)}",
                "unknown_fields": unknown,
                "accepted_fields": sorted(_FACT_FIELDS),
            },
            ai_instruction="STOP_RETRYING. 字段名必须取自 accepted_fields，不要自创字段。",
        )


def _require_fields_legal(cmd, db):
    _schema_payload(cmd)


def _require_account_exists(cmd, db):
    if db.query(models.Account).filter(models.Account.id == cmd.account_id).first() is None:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)


def _require_fact_exists(cmd, db):
    get_qualification_fact(db, cmd.account_id, cmd.fact_id)


def _require_open_qualification_fact(cmd,db):
    if not isinstance(cmd,CreateQualificationFact):
        row=get_qualification_fact(db,cmd.account_id,cmd.fact_id)
        require_unsealed_qualification_period(db,cmd.account_id,row.caliber,row.year,row.quarter)
    if not isinstance(cmd,DeleteQualificationFact):
        data=_schema_payload(cmd)
        require_unsealed_qualification_period(db,cmd.account_id,data.caliber,data.year,data.quarter)


def _audit_values(row):
    return {key:(str(value) if key=='total_assets_yuan' and value is not None else value)
            for key in _COMPARE_FIELDS for value in (getattr(row,key),)}


# ── 新增 ──

@dataclass
class CreateQualificationFact(Command):
    business_date_field = NO_BUSINESS_DATE  # 资格事实按属期归属，不受月结闸门管
    changes: dict = field(default_factory=dict)

    contract = CommandContract(
        impact=QUALIFICATION_IMPACT,
        validation=(
            ValidationCheck("fact_fields_known", _require_fields_known),
            ValidationCheck("fact_fields_legal", _require_fields_legal),
            ValidationCheck("account_exists", _require_account_exists),
            ValidationCheck("actual_qualification_period_unsealed", _require_open_qualification_fact),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="create",
                entity_type=LOG_ENTITY_TYPE,
                entity_id=result["fact_id"],
                detail=(f"新增资格事实行: {result['caliber']} {result['period']}, "
                        f"核实状态={result['verify_status']}"),
            ),
        ),
    )


@register(CreateQualificationFact)
class CreateQualificationFactHandler(CommandHandler):
    def handle(self, cmd: CreateQualificationFact, db: Any) -> Any:
        payload = _schema_payload(cmd)
        row = create_qualification_fact(db, cmd.account_id, payload)
        return {
            "fact_id": row.id,
            "caliber": row.caliber,
            "period": _period_text(row.year, row.quarter),
            "verify_status": row.verify_status,
            # 万元→元是服务端换算的，回执里带上结果，调用方不必自己按单位再算一遍
            "total_assets_yuan": _yuan(row.total_assets_yuan),
            "asset_input_text": row.asset_input_text,
        }


# ── 整行更新 ──

@dataclass
class UpdateQualificationFact(Command):
    business_date_field = NO_BUSINESS_DATE
    fact_id: int = 0
    # 整行更新（编辑表单提交全量字段），不是部分 patch
    changes: dict = field(default_factory=dict)

    contract = CommandContract(
        impact=QUALIFICATION_IMPACT,
        validation=(
            ValidationCheck("fact_fields_known", _require_fields_known),
            ValidationCheck("fact_fields_legal", _require_fields_legal),
            ValidationCheck("account_exists", _require_account_exists),
            ValidationCheck("fact_exists", _require_fact_exists),
            ValidationCheck("actual_qualification_period_unsealed", _require_open_qualification_fact),
        ),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="update",
                entity_type=LOG_ENTITY_TYPE,
                entity_id=result["fact_id"],
                detail=result["audit_detail"],
                business_source=result["audit_evidence"],
            ),
        ),
    )


@register(UpdateQualificationFact)
class UpdateQualificationFactHandler(CommandHandler):
    def handle(self, cmd: UpdateQualificationFact, db: Any) -> Any:
        payload = _schema_payload(cmd)
        before = get_qualification_fact(db, cmd.account_id, cmd.fact_id)
        old_period = _period_text(before.year, before.quarter)
        old_values = {name: getattr(before, name) for name in _COMPARE_FIELDS}
        original_evidence=_audit_values(before)
        row = update_qualification_fact(db, cmd.account_id, cmd.fact_id, payload)
        changed = [name for name in _COMPARE_FIELDS
                   if old_values[name] != getattr(row, name)]
        new_period = _period_text(row.year, row.quarter)
        return {
            "fact_id": row.id,
            "caliber": row.caliber,
            "period": new_period,
            "verify_status": row.verify_status,
            "total_assets_yuan": _yuan(row.total_assets_yuan),
            "asset_input_text": row.asset_input_text,
            "changed_fields": changed,
            "audit_evidence": {"before":original_evidence,"after":_audit_values(row)},
            # 审计在命令现场组装：口径/年度换了要把旧属期一起记下，
            # 否则事后只看到「更新了某行」，不知道它原来属于哪个期间
            "audit_detail": (
                f"更新资格事实行 ID={row.id}: {old_period} → {new_period}; "
                f"变更={('、'.join(changed)) if changed else '无字段变化（仅重存）'}"
            ),
        }


# ── 删除（不可逆，进确认闸） ──

@dataclass
class DeleteQualificationFact(Command):
    business_date_field = NO_BUSINESS_DATE
    fact_id: int = 0

    contract = CommandContract(
        impact=QUALIFICATION_IMPACT,
        validation=(
            ValidationCheck("account_exists", _require_account_exists),
            ValidationCheck("fact_exists", _require_fact_exists),
            ValidationCheck("actual_qualification_period_unsealed", _require_open_qualification_fact),
        ),
        # 删行不可逆：AI 发起时必须由人在前端点确认
        confirmation=ConfirmationDecl(
            summary="删除小微资格事实行 #{fact_id}（删除后该属期的判定依据查不回来）"),
        audit=lambda cmd, db, result: (
            AuditRecord(
                operation="delete",
                entity_type=LOG_ENTITY_TYPE,
                entity_id=result["deleted_fact_id"],
                detail=result["audit_detail"],
                business_source=result["audit_evidence"],
            ),
        ),
    )


@register(DeleteQualificationFact)
class DeleteQualificationFactHandler(CommandHandler):
    def handle(self, cmd: DeleteQualificationFact, db: Any) -> Any:
        row = get_qualification_fact(db, cmd.account_id, cmd.fact_id)
        # 删之前把行内容记全：行没了，审计日志是唯一还能回答「删了什么」的地方
        detail = (f"删除资格事实行: ID={row.id}, {_period_text(row.year, row.quarter)}, "
                  f"核实状态={row.verify_status}, 员工数={row.employee_count}, "
                  f"资产={row.asset_input_text or row.total_assets_yuan}")
        original_evidence=_audit_values(row)
        delete_qualification_fact(db, cmd.account_id, cmd.fact_id)
        return {
            "deleted_fact_id": cmd.fact_id,
            "period": _period_text(row.year, row.quarter),
            "verify_status": row.verify_status,
            "audit_detail": detail,
            "audit_evidence": {"original":original_evidence},
        }

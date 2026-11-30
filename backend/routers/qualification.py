"""小微资格期间事实 API — 维护入口 + 共用取数入口

- 维护：POST/PUT/DELETE /api/accounts/{account_id}/qualification-facts
- 取数：GET /api/accounts/{account_id}/qualification?ref_date=YYYY-MM-DD

取数端点是接口、前端与 AI 助手的唯一资格判定取数入口（resolver 结果原样
返回），不再各自判优惠。口径选择、冲突降级、缺项待核的规则全部在
policy/qualification.resolve_qualification，本路由不做第二份判定。
"""

from dataclasses import asdict
from datetime import date
from typing import List

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from crud.base import get_account, log_op
from crud.finance.qualification import (
    create_qualification_fact,
    delete_qualification_fact,
    get_qualification_fact,
    list_qualification_facts,
    update_qualification_fact,
)
from database import get_db
from account_dep import get_operator
from policy.qualification import resolve_qualification
from schemas.qualification import (
    QualificationAssessmentOut,
    QualificationFactCreate,
    QualificationFactOut,
    QualificationFactUpdate,
)
from routers._commands import write_transaction

router = APIRouter()


@router.get("/{account_id}/qualification-facts", response_model=List[QualificationFactOut])
def get_qualification_facts(account_id: int, db: Session = Depends(get_db)):
    """列出账本全部所属期资格事实行（按年度/口径/季度排序，管理列表用）"""
    get_account(db, account_id)
    rows = list_qualification_facts(db, account_id)
    return [QualificationFactOut.model_validate(row) for row in rows]


@router.post("/{account_id}/qualification-facts", response_model=QualificationFactOut)
def post_qualification_fact(account_id: int, body: QualificationFactCreate,
                            operator: str = Depends(get_operator),
                            db: Session = Depends(get_db)):
    """新增一条所属期资格事实行（同口径同所属期唯一，重复录入 409）

    资产金额值 + 单位（元/万元）必须成对显式传入，落库统一换算成元并保留
    原表表述；缺失字段保持空，不用 0 顶替。
    """
    get_account(db, account_id)
    with write_transaction(db):
        row = create_qualification_fact(db, account_id, body)
        log_op(db, account_id, "create", "entity_qualification_fact", row.id,
               f"新增资格事实行: {row.caliber} {row.year} Q{row.quarter if row.quarter else '-'}",
               operator=operator)
    db.refresh(row)
    return QualificationFactOut.model_validate(row)


@router.put("/{account_id}/qualification-facts/{fact_id}", response_model=QualificationFactOut)
def put_qualification_fact(account_id: int, fact_id: int, body: QualificationFactUpdate,
                           operator: str = Depends(get_operator),
                           db: Session = Depends(get_db)):
    """整行更新资格事实行（口径/年度/季度变更时重查唯一键，撞键 409）"""
    get_account(db, account_id)
    with write_transaction(db):
        row = update_qualification_fact(db, account_id, fact_id, body)
        log_op(db, account_id, "update", "entity_qualification_fact", row.id,
               f"更新资格事实行: {row.caliber} {row.year} Q{row.quarter if row.quarter else '-'}",
               operator=operator)
    db.refresh(row)
    return QualificationFactOut.model_validate(row)


@router.delete("/{account_id}/qualification-facts/{fact_id}")
def remove_qualification_fact(account_id: int, fact_id: int,
                              operator: str = Depends(get_operator),
                              db: Session = Depends(get_db)):
    """删除一条资格事实行（误录入的清理入口；判定结论以行级核实状态表达，不靠删行改史）"""
    get_account(db, account_id)
    get_qualification_fact(db, account_id, fact_id)
    with write_transaction(db):
        delete_qualification_fact(db, account_id, fact_id)
        log_op(db, account_id, "delete", "entity_qualification_fact", fact_id,
               f"删除资格事实行: ID={fact_id}", operator=operator)
    return {"ok": True, "deleted_fact_id": fact_id}


@router.get("/{account_id}/qualification", response_model=QualificationAssessmentOut)
def get_qualification(account_id: int,
                      ref_date: date = Query(..., description="所属期参照日 YYYY-MM-DD"),
                      db: Session = Depends(get_db)):
    """按所属期取小微资格判定结果（接口/前端/助手共用取数入口）

    ref_date 必填：12 月走年度汇算口径，其余月份按所在季度走预缴口径；
    缺失/冲突一律待核，缺值返回 null 不是 0，不用账本当前值顶替。
    """
    get_account(db, account_id)
    assessment = resolve_qualification(db, account_id, ref_date)
    payload = asdict(assessment)
    payload["ref_date"] = assessment.ref_date.isoformat()
    return QualificationAssessmentOut.model_validate(payload)

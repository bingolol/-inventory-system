"""#36 知识规则只读 API：/api/knowledge/rules、/coverage、/gaps。"""
from __future__ import annotations

from typing import Union

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from database import get_db
from schemas.knowledge_rules import RuleGapOut, RuleListOut, RuleOut
from services import knowledge_rules

router = APIRouter()


@router.get('/coverage')
def get_coverage(as_of: str | None = Query(None), account_id: int | None = Query(None),
                 db: Session = Depends(get_db)) -> dict:
    """返回覆盖矩阵；as_of 决定使用的规则版本。"""
    return knowledge_rules.coverage(db, as_of=as_of, account_id=account_id)


@router.get('/gaps')
def get_gaps(as_of: str | None = Query(None), account_id: int | None = Query(None),
             db: Session = Depends(get_db)) -> dict:
    """返回显式缺口、待核实和 missing 项。"""
    return knowledge_rules.gaps(db, as_of=as_of, account_id=account_id)


@router.get('/rules/{rule_id}', response_model=Union[RuleOut, RuleGapOut])
def get_rule(rule_id: str, as_of: str | None = Query(None),
             account_id: int | None = Query(None),
             version: int | None = Query(None, ge=1),
             db: Session = Depends(get_db)) -> dict:
    """按 rule_id 解析版本；目标期末无生效版本时返回显式 gap。"""
    return knowledge_rules.get_rule(db, rule_id, as_of=as_of, account_id=account_id,
                                    version=version)


@router.get('/rules', response_model=RuleListOut)
def list_rules(rule_id: str | None = Query(None),
               domain: str | None = Query(None),
               scope: str | None = Query(None),
               status: str | None = Query(None),
               target_type: str | None = Query(None),
               target_key: str | None = Query(None),
               q: str | None = Query(None),
               as_of: str | None = Query(None),
               account_id: int | None = Query(None),
               version: int | None = Query(None, ge=1),
               db: Session = Depends(get_db)) -> dict:
    """按规则、领域、版本状态或关联目标过滤。"""
    return knowledge_rules.list_rules(
        db, rule_id=rule_id, domain=domain, scope=scope, status=status,
        target_type=target_type, target_key=target_key, q=q, as_of=as_of,
        account_id=account_id, version=version,
    )

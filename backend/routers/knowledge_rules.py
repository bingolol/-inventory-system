"""#36 知识规则只读 API。"""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from database import get_db
from services import knowledge_rules

router = APIRouter()


@router.get('/coverage')
def get_coverage(db: Session = Depends(get_db)) -> dict:
    """返回知识规则覆盖矩阵。"""
    return knowledge_rules.coverage(db)


@router.get('/gaps')
def get_gaps(db: Session = Depends(get_db)) -> dict:
    """返回所有显式 gap 与 missing 项。"""
    return knowledge_rules.gaps(db)


@router.get('/{rule_id}')
def get_rule(rule_id: str, db: Session = Depends(get_db)) -> dict:
    """按 rule_id 精确取规则。"""
    return knowledge_rules.get_rule(db, rule_id)


@router.get('')
def list_rules(report_type: str | None = Query(None),
               line_no: str | None = Query(None, description='报表行次，正整数'),
               account_code: str | None = Query(None),
               tax_type: str | None = Query(None),
               business_scene: str | None = Query(None),
               db: Session = Depends(get_db)) -> dict:
    """按报表行、科目、税种或业务场景过滤规则。"""
    return knowledge_rules.list_rules(
        db, report_type=report_type, line_no=line_no, account_code=account_code,
        tax_type=tax_type, business_scene=business_scene,
    )

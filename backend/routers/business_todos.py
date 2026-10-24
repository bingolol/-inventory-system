"""网页和助手共用同一待办来源及决定命令。"""
from datetime import date
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from account_dep import get_account_id
from database import get_db
from routers._commands import dispatch_endpoint
from commands.business_todo_commands import SaveTodoDecision
from schemas.business_todo import TodoDecisionInput
from services.business_todos import list_business_todos

router = APIRouter()
router.add_api_route('/decision', dispatch_endpoint(SaveTodoDecision, TodoDecisionInput), methods=['POST'])


@router.get('')
def get_business_todos(as_of: date, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return list_business_todos(db, account_id, as_of)

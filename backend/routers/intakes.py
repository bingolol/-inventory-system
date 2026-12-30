"""资料收件路由：上传原件、补全票面草稿、确认入账

上传只生成收件草稿，不直接创建正式发票；入账统一由 PostInvoiceIntake 派发创建发票命令。
"""

import mimetypes
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from account_dep import get_account_id, get_operator
from commands.base import dispatch
from routers._commands import write_transaction
from commands.intake_commands import (
    register_uploaded_original,
    DeleteInvoiceIntake,
    ExtractInvoiceIntake,
    PostInvoiceIntake,
    UpdateInvoiceIntake,
    UpdateIntakeNotes,
)
import crud.intake as intake_crud
from database import get_db
from errors import BusinessError, ErrorCode
from models import InvoiceIntake
from schemas.intake import (IntakeDraftUpdate, IntakeList, IntakeNotesUpdate, IntakeOut,
                            IntakePostRequest)
from services.attachments import IntakeUpload, MAX_PDF, read_intake_original
from commands.intake_business_commands import SaveIntakeBusinessFacts, PreviewIntakeBusiness, ExecuteIntakeBusiness
from crud.intake_business import business_out, read_business
from schemas.intake_business import SaveFactsInput, BusinessOut, ExecuteBusinessInput

router = APIRouter()

def _intake_out(intake: InvoiceIntake, duplicate: bool = False) -> IntakeOut:
    """ORM → 输出模型，并附上文件是否重复的提示"""
    out = IntakeOut.model_validate(intake)
    out.duplicate = duplicate
    return out


@router.post("/upload", response_model=IntakeOut)
async def upload_intake(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """上传PDF或图片原件，逐份保存候选和人工补录入口。"""
    original = IntakeUpload(file.filename, await file.read(MAX_PDF + 1))
    try:
        with write_transaction(db):
            intake, duplicate = register_uploaded_original(db, account_id, operator, original)
    except Exception:
        original.discard_uncommitted()
        raise
    return _intake_out(intake, duplicate)


@router.get("", response_model=IntakeList)
def list_intakes(
    status: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """按账本列出收件记录，可按状态和关键字筛选"""
    total, items = intake_crud.list_intakes(db, account_id, status, keyword, skip, limit)
    return IntakeList(total=total, items=[_intake_out(item) for item in items])


@router.get("/{intake_id}", response_model=IntakeOut)
def get_intake(
    intake_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """查看单份收件及其缺失项"""
    intake = intake_crud.get_intake(db, account_id, intake_id)
    if not intake:
        raise BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={"intake_id": intake_id})
    return _intake_out(intake)


@router.patch("/{intake_id}", response_model=IntakeOut)
def update_intake(
    intake_id: int,
    data: IntakeDraftUpdate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """补全或修正票面草稿，仅待补全状态可修改"""
    changes = data.model_dump(exclude_unset=True)
    intake = dispatch(
        UpdateInvoiceIntake(
            account_id=account_id,
            operator=operator,
            intake_id=intake_id,
            changes=changes,
        ),
        db,
    )
    db.refresh(intake)
    return _intake_out(intake)


@router.patch("/{intake_id}/notes", response_model=IntakeOut)
def update_intake_notes(
    intake_id: int,
    data: IntakeNotesUpdate,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """只更正备注并记录原因；已关联收件可改，已入账收件仍锁定"""
    intake = dispatch(
        UpdateIntakeNotes(
            account_id=account_id,
            operator=operator,
            intake_id=intake_id,
            notes=data.notes,
            reason=data.reason,
        ),
        db,
    )
    db.refresh(intake)
    return _intake_out(intake)


@router.post("/{intake_id}/post", response_model=IntakeOut)
def post_intake(
    intake_id: int,
    data: Optional[IntakePostRequest] = None,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
    operator: str = Depends(get_operator),
):
    """校验必填项后正式入账；重复调用幂等返回，不生成第二张发票。

    # 入账就是建票，蓝票必须给出订单去向（data 里的建单动作与明细行），
    缺省不补默认值，由 CreateInvoice 的同一个守卫拒绝。
    """
    order = data or IntakePostRequest()
    result = dispatch(
        PostInvoiceIntake(
            account_id=account_id,
            operator=operator,
            intake_id=intake_id,
            items=[item.model_dump() for item in order.items],
            sale_order_action=order.sale_order_action,
            purchase_order_action=order.purchase_order_action,
            related_order_id=order.related_order_id,
            payment_method=order.payment_method,
            purpose=order.purpose,
        ),
        db,
    )
    intake = result["intake"]
    db.refresh(intake)
    return _intake_out(intake)


@router.post('/{intake_id}/extract', response_model=IntakeOut)
def extract_intake(
    intake_id: int, db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id), operator: str = Depends(get_operator),
):
    """重新提取仅更新候选，不覆盖用户已保存的草稿。"""
    intake = dispatch(ExtractInvoiceIntake(account_id=account_id, operator=operator, intake_id=intake_id), db)
    return _intake_out(intake)


@router.delete('/{intake_id}')
def delete_intake(
    intake_id: int, db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id), operator: str = Depends(get_operator),
):
    """取消未入账的资料收件草稿，保留原件文件用于核对与恢复。"""
    result = dispatch(
        DeleteInvoiceIntake(account_id=account_id, operator=operator, intake_id=intake_id),
        db,
    )
    # 取消草稿不销毁原件，尤其不能按旧绝对路径猜测文件归属。
    file_removed = False
    return {'intake_id': result['intake_id'], 'removed_facts': result['removed_facts'],
            'original_file_removed': file_removed}


@router.get("/{intake_id}/file")
def get_intake_file(
    intake_id: int,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id),
):
    """返回收件原件，供入账前核对"""
    intake = intake_crud.get_intake(db, account_id, intake_id)
    if not intake:
        raise BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={"intake_id": intake_id})
    try:
        original = read_intake_original(db, intake)
    except BusinessError as error:
        if error.code != ErrorCode.ORDER_NOT_FOUND:
            raise
        raise BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={"intake_id": intake_id}) from error
    return FileResponse(original, media_type=mimetypes.guess_type(original)[0] or 'application/octet-stream',
                        filename=intake.original_filename or original.name,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get('/{intake_id}/business', response_model=BusinessOut)
def get_intake_business(intake_id: int, db: Session = Depends(get_db), account_id: int = Depends(get_account_id)):
    return read_business(db, account_id, intake_id)


@router.patch('/{intake_id}/business/facts', response_model=BusinessOut)
def save_intake_business_facts(intake_id: int, data: SaveFactsInput, db: Session = Depends(get_db),
                               account_id: int = Depends(get_account_id), operator: str = Depends(get_operator)):
    row = dispatch(SaveIntakeBusinessFacts(account_id=account_id, operator=operator,
        intake_id=intake_id, expected_revision=data.expected_revision,
        changes=data.changes.model_dump(mode='json', exclude_unset=True)), db)
    return business_out(db, account_id, row)


@router.post('/{intake_id}/business/preview', response_model=BusinessOut)
def preview_intake_business(intake_id: int, db: Session = Depends(get_db),
                            account_id: int = Depends(get_account_id), operator: str = Depends(get_operator)):
    row = dispatch(PreviewIntakeBusiness(account_id=account_id, operator=operator, intake_id=intake_id), db)
    return business_out(db, account_id, row)


@router.post('/{intake_id}/business/execute', response_model=BusinessOut)
def execute_intake_business(intake_id: int, data: ExecuteBusinessInput, db: Session = Depends(get_db),
                            account_id: int = Depends(get_account_id), operator: str = Depends(get_operator)):
    row = dispatch(ExecuteIntakeBusiness(account_id=account_id, operator=operator,
        intake_id=intake_id, preview_token=data.preview_token), db)
    return business_out(db, account_id, row)

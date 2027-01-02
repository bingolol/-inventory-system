"""真实原单的图片上传、授权读取与解除关联。"""
from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from account_dep import get_account_id
from database import get_db
from image_utils import MAX_SIZE
from services import attachments
from schemas.attachment import ImageAttachmentDescriptor, ImageAttachmentListOut
from schemas.action_receipts import ImageRetirementOut


router = APIRouter()


@router.post("/api/upload/image", response_model=ImageAttachmentDescriptor)
async def upload_image(file: UploadFile = File(...), business_type: str = Form(...),
                       record_id: int = Form(...), account_id: int = Depends(get_account_id),
                       db: Session = Depends(get_db)):
    return attachments.save_image(db, account_id, kind=business_type, ident=record_id,
        filename=file.filename, mime_type=file.content_type, content=await file.read(MAX_SIZE + 1))


@router.put("/api/upload/image")
async def replace_image(file: UploadFile = File(...), business_type: str = Form(...),
                        record_id: int = Form(...), old_image_url: str = Form(...),
                        account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return attachments.save_image(db, account_id, kind=business_type, ident=record_id, filename=file.filename,
        mime_type=file.content_type, content=await file.read(MAX_SIZE + 1), replace_url=old_image_url)


@router.delete("/api/upload/image", response_model=ImageRetirementOut)
def delete_image(image_url: str, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    return attachments.retire_image(db, account_id, image_url)


@router.get("/api/attachments/images", response_model=ImageAttachmentListOut)
def list_images(business_type: str, record_id: int, account_id: int = Depends(get_account_id),
                db: Session = Depends(get_db)):
    return attachments.list_images(db, account_id, business_type, record_id)


class BindAttachment(BaseModel):
    business_type: str
    record_id: int = Field(gt=0)


@router.post("/api/attachments/images/{image_id}/bind", response_model=ImageAttachmentDescriptor)
def bind_image(image_id: str, body: BindAttachment, account_id: int = Depends(get_account_id),
               db: Session = Depends(get_db)):
    return attachments.bind_image(db, account_id, image_id, body.business_type, body.record_id)


@router.get("/api/attachments/images/{image_id}")
def get_image(image_id: str, account_id: int = Depends(get_account_id), db: Session = Depends(get_db)):
    path, mime_type = attachments.image_path(db, account_id, image_id)
    return FileResponse(path, media_type=mime_type,
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})

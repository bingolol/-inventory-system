"""账套授权下的原件操作：先核账户与真实原单，不凭文件名认领。"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from hashlib import file_digest, sha256
from pathlib import Path

import models
from enums import INTAKE_UPLOAD_SUFFIXES
from errors import BusinessError, ErrorCode
from image_utils import ALLOWED_TYPES, MAX_SIZE
from ledger_authority import require_authorized_ledger
from ledger_identity import new_ledger_uid, valid_ledger_uid
from models_attachments import BusinessImageAttachment
from operation_result import EntityType
from uow import unit_of_work
from workspace import get_uploads_dir


API_PREFIX = "/api/attachments/images/"
_ENTITIES = {
    EntityType.EXPENSE.value: models.Expense,
    EntityType.INVOICE.value: models.Invoice,
    "personal": models.PersonalTransaction,
    "purchase": models.PurchaseOrder,
    "sale": models.SaleOrder,
}


def _missing():
    return BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                         data={"order_type": "附件或原始记录", "order_id": 0})


def _get_entity(db, scope, kind, ident):
    cls = _ENTITIES.get(kind)
    if cls is None or type(ident) is not int or ident <= 0:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "请先保存本账套的真实业务记录，再添加图片。"})
    obj = db.query(cls).filter(cls.account_id == scope.account_id, cls.id == ident).one_or_none()
    if obj is None:
        raise _missing()
    return obj


def _active_row(db, scope, kind, ident):
    return db.query(BusinessImageAttachment).filter_by(account_id=scope.account_id,
        ledger_uid=scope.ledger_uid, entity_kind=kind, entity_id=ident, retired_at=None).one_or_none()


def _from_id(db, scope, ident):
    if not valid_ledger_uid(ident):
        raise _missing()
    row = db.query(BusinessImageAttachment).filter_by(
        id=ident, account_id=scope.account_id, ledger_uid=scope.ledger_uid, retired_at=None).one_or_none()
    if row is None:
        raise _missing()
    if row.entity_id is None:
        if scope.authenticated_user_id != row.uploader_id:
            raise _missing()
    else:
        _get_entity(db, scope, row.entity_kind, row.entity_id)
    return row


def _safe_path(uid, filename):
    root = Path(get_uploads_dir()).resolve()
    if not valid_ledger_uid(uid) or Path(filename).name != filename or not filename or "\\" in filename:
        raise _missing()
    folder = root / uid
    path = folder / filename
    if folder.is_symlink() or path.is_symlink() or not path.resolve().is_relative_to(root):
        raise _missing()
    return path


def _published(row):
    return {"id": row.id, "image_url": API_PREFIX + row.id, "mime_type": row.mime_type,
            "filename": row.filename}


def _verify_image(content, mime_type):
    def right_header():
        if mime_type == "image/png":
            return content.startswith(b"\x89PNG\r\n\x1a\n")
        if mime_type == "image/jpeg":
            return content.startswith(b"\xff\xd8\xff")
        if mime_type == "image/gif":
            return content.startswith((b"GIF87a", b"GIF89a"))
        return mime_type == "image/webp" and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if not right_header() or len(content) > MAX_SIZE:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "仅支持5MB以内的 JPEG、PNG、GIF、WebP 图片原件。"})


def save_image(db, account_id, *, kind, ident, filename, mime_type, content, replace_url=None):
    _verify_image(content, mime_type)
    written = None
    try:
        with unit_of_work(db):
            scope = require_authorized_ledger(db, account_id=account_id, write=True)
            if kind not in _ENTITIES or type(ident) is not int or ident < 0:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "请选择有效的图片业务类型与原单。"})
            if ident == 0 and replace_url is not None:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "待绑定原件必须保留原记录，不能覆盖暂存文件。"})
            if ident > 0:
                _get_entity(db, scope, kind, ident)
            original = _active_row(db, scope, kind, ident) if ident > 0 else None
            if (replace_url is not None and (original is None or replace_url != API_PREFIX + original.id)
                    or replace_url is None and original is not None):
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "活动附件已变化，请刷新原业务后再核对，不要重复上传。"})
            if original is not None:
                original.retired_at = datetime.now()
                db.flush()
            opaque = new_ledger_uid()
            stored_name = opaque + "." + ALLOWED_TYPES[mime_type]
            target = _safe_path(scope.ledger_uid, stored_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                written = target
                output.write(content)
            row = BusinessImageAttachment(
                id=opaque, account_id=scope.account_id, ledger_uid=scope.ledger_uid,
                entity_kind=kind, entity_id=ident if ident > 0 else None,
                uploader_id=scope.authenticated_user_id,
                filename=Path((filename or stored_name).replace("\\", "/")).name[:255],
                mime_type=mime_type, stored_name=stored_name,
            )
            db.add(row)
            db.flush()
            result = _published(row)
        return result
    except Exception:
        if written is not None:
            written.unlink(missing_ok=True)
        raise


def list_images(db, account_id, kind, ident):
    scope = require_authorized_ledger(db, account_id=account_id)
    if kind not in _ENTITIES:
        raise _missing()
    if ident == 0:
        pending = db.query(BusinessImageAttachment).filter_by(account_id=scope.account_id,
            ledger_uid=scope.ledger_uid, entity_kind=kind, entity_id=None,
            uploader_id=scope.authenticated_user_id, retired_at=None).order_by(
                BusinessImageAttachment.created_at.desc()).all()
        return {"items": [_published(row) for row in pending], "legacy_pending": False}
    entity = _get_entity(db, scope, kind, ident)
    row = _active_row(db, scope, kind, ident)
    legacy = entity.image_url
    pending = bool(legacy) and not legacy.startswith(API_PREFIX) and db.query(
        BusinessImageAttachment.id).filter_by(account_id=scope.account_id, ledger_uid=scope.ledger_uid,
            entity_kind=kind, entity_id=ident, legacy_ref=legacy).first() is None
    return {"items": [_published(row)] if row else [], "legacy_pending": pending}


def bind_image(db, account_id, ident, kind, record_id):
    with unit_of_work(db):
        scope = require_authorized_ledger(db, account_id=account_id, write=True)
        _get_entity(db, scope, kind, record_id)
        row = _from_id(db, scope, ident)
        if row.entity_kind != kind or (row.entity_id is not None and row.entity_id != record_id):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "图片与本次真实原单不匹配，已保留原附件。"})
        if row.entity_id is None:
            if _active_row(db, scope, kind, record_id) is not None:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "原单已有活动图片，请先核对，不会自动替换。"})
            row.entity_id = record_id
            db.flush()
        result = _published(row)
    return result


def image_path(db, account_id, ident):
    scope = require_authorized_ledger(db, account_id=account_id)
    row = _from_id(db, scope, ident)
    path = _safe_path(scope.ledger_uid, row.stored_name)
    if not path.is_file():
        raise _missing()
    if row.legacy_digest is not None:
        with path.open("rb") as file:
            if file_digest(file, "sha256").hexdigest() != row.legacy_digest:
                raise _missing()
    return path, row.mime_type


def retire_image(db, account_id, url):
    if not isinstance(url, str) or not url.startswith(API_PREFIX):
        raise _missing()
    with unit_of_work(db):
        scope = require_authorized_ledger(db, account_id=account_id, write=True)
        row = _from_id(db, scope, url[len(API_PREFIX):])
        row.retired_at = datetime.now()
    return {"message": "已移除当前关联，历史原件保留。"}


PDF_REF = "owned-pdf:"
MAX_PDF = 20 * 1024 * 1024


def _verified_pdf_path(value):
    from workspace import get_pdfs_dir
    root = Path(get_pdfs_dir()).resolve()
    candidate = Path(value)
    resolved = candidate.resolve()
    if candidate.is_symlink() or not resolved.is_relative_to(root) or not resolved.is_file():
        raise _missing()
    return resolved


INTAKE_REF = "owned-intake:"
_intake_invoice_source = ContextVar("intake_invoice_original_source", default=None)


def _intake_file_reference(uid, stored_name):
    return f"{INTAKE_REF}{uid}/{stored_name}"


def _intake_reference_path(scope, reference):
    if reference.startswith(INTAKE_REF):
        owner, separator, name = reference[len(INTAKE_REF):].partition("/")
        if owner != scope.ledger_uid or not separator:
            raise _missing()
        return _verified_pdf_path(_pdf_location(scope, name))
    return _verified_pdf_path(reference)


def read_intake_original(db, intake):
    """只在具备真实账套访问权、原件在工作区且内容指纹吻合后读其原文件。"""
    if not intake.file_path or not intake.file_sha256:
        raise _missing()
    scope = require_authorized_ledger(db, account_id=intake.account_id)
    path = _intake_reference_path(scope, intake.file_path)
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != intake.file_sha256:
            raise _missing()
    return path


class IntakeUpload:
    """HTTP/MCP共用，一次实际写事务内保存；失败由拥有提交点的调用方回收新文件。"""

    def __init__(self, filename, content):
        self.filename = Path((filename or "").replace(chr(92), "/")).name[:255]
        self.suffix = Path(self.filename).suffix.lower()
        if self.suffix not in INTAKE_UPLOAD_SUFFIXES:
            raise BusinessError(code=ErrorCode.INTAKE_UNSUPPORTED_FORMAT, data={"filename": self.filename})
        if not content or len(content) > MAX_PDF:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "收件原件不能为空且不能超过20MB。"})
        self.content = content
        self.digest = sha256(content).hexdigest()
        self.written = None

    def store(self, scope):
        name = f"intake_{new_ledger_uid()}{self.suffix}"
        target = _pdf_location(scope, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            self.written = target
            output.write(self.content)
        return _intake_file_reference(scope.ledger_uid, name)

    def discard_uncommitted(self):
        if self.written is not None:
            self.written.unlink(missing_ok=True)


@contextmanager
def intake_invoice_original(db, intake):
    """唯有收件编排的实际ORM原单可以把已有原件随这一笔正式入账。"""
    from sqlalchemy.orm import object_session

    if object_session(intake) is not db or intake.id is None:
        raise _missing()
    marker = _intake_invoice_source.set((db, intake))
    try:
        yield
    finally:
        _intake_invoice_source.reset(marker)


def _pdf_location(scope, filename):
    from workspace import get_pdfs_dir
    root = Path(get_pdfs_dir()).resolve()
    folder = root / scope.ledger_uid
    path = folder / filename
    if folder.is_symlink() or path.is_symlink() or Path(filename).name != filename or not path.resolve().is_relative_to(root):
        raise _missing()
    return path


def save_pending_pdf(db, account_id, content):
    """发票建单前的私有原件暂存，此处不建票、未领用不对其他操作者开放。"""
    import hashlib
    from models_attachments import BusinessPdfOriginal
    if len(content) > MAX_PDF or not content.startswith(b"%PDF-"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "仅支持20MB以内的 PDF 原件。"})
    written = None
    try:
        with unit_of_work(db):
            scope = require_authorized_ledger(db, account_id=account_id, write=True)
            ident = new_ledger_uid()
            stored_name = ident + ".pdf"
            target = _pdf_location(scope, stored_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                written = target
                output.write(content)
            db.add(BusinessPdfOriginal(id=ident, account_id=account_id, ledger_uid=scope.ledger_uid,
                uploader_id=scope.authenticated_user_id, stored_name=stored_name,
                digest=hashlib.sha256(content).hexdigest()))
            db.flush()
        return {"pdf_path": PDF_REF + ident}
    except Exception:
        if written is not None:
            written.unlink(missing_ok=True)
        raise


def bind_invoice_original(db, account_id, invoice, *, existing_ref=None):
    """在保存发票的同一事务锁下绑定原件；不认用户提供的路径或未知旧引用。"""
    from models_attachments import BusinessPdfOriginal
    ref = invoice.pdf_path
    if not ref or ref == existing_ref:
        return
    scope = require_authorized_ledger(db, account_id=account_id, write=True)
    if ref.startswith(PDF_REF):
        ident = ref[len(PDF_REF):]
        row = db.query(BusinessPdfOriginal).filter_by(id=ident, ledger_uid=scope.ledger_uid,
                    account_id=account_id).one_or_none() if valid_ledger_uid(ident) else None
        if (row is None or row.invoice_id not in (None, invoice.id) or
                row.invoice_id is None and row.uploader_id != scope.authenticated_user_id):
            raise _missing()
        if not _pdf_location(scope, row.stored_name).is_file():
            raise _missing()
        row.invoice_id = invoice.id
        db.flush()
        return
    origin = _intake_invoice_source.get()
    if origin is None or origin[0] is not db:
        raise _missing()
    intake = origin[1]
    if (intake.account_id != account_id or intake.file_path != ref
            or intake.invoice_id not in (None, invoice.id)):
        raise _missing()
    read_intake_original(db, intake)


def invoice_original_path(db, account_id, invoice):
    from models_attachments import BusinessPdfOriginal
    scope = require_authorized_ledger(db, account_id=account_id)
    ref = invoice.pdf_path
    if not ref:
        raise _missing()
    query = db.query(BusinessPdfOriginal).filter_by(account_id=account_id, ledger_uid=scope.ledger_uid,
                                                   invoice_id=invoice.id)
    if ref.startswith(PDF_REF):
        linked = query.filter_by(id=ref[len(PDF_REF):]).one_or_none()
    else:
        linked = query.filter_by(legacy_ref=ref).one_or_none()
    if linked is not None:
        path = _verified_pdf_path(_pdf_location(scope, linked.stored_name))
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != linked.digest:
                raise _missing()
        return path
    # 已有收件与发票的确切父记录、工作区与原件指纹可证明旧关联，无须按文件名猜。
    intake = db.query(models.InvoiceIntake).filter_by(account_id=account_id,
                           invoice_id=invoice.id, file_path=ref).one_or_none()
    if intake is None:
        raise _missing()
    return read_intake_original(db, intake)

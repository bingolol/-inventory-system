import os
import re
import sqlite3
import shutil
import zipfile
from contextlib import closing
from datetime import datetime
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from pathlib import Path
from fastapi import APIRouter, Depends, Header
from fastapi.responses import FileResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from database import SchemaMismatchError, get_db, verify_schema_matches_models
from dependencies import get_user_from_token
from enums import UserRole
from errors import BusinessError, ErrorCode

import workspace

router = APIRouter()

# 通过 workspace 模块获取路径，支持打包模式
BACKUP_ROOT = workspace.get_backup_dir()
DB_PATH = workspace.get_db_path()
UPLOADS_DIR = workspace.get_uploads_root()
PDFS_DIR = workspace.get_pdfs_dir()
MAX_BACKUPS = 12  # 保留最近 12 份（约 3 个月）


def require_admin(authorization: str = Header("", alias="Authorization"),
                  db: Session = Depends(get_db)) -> str:
    """整库备份含全实例数据库与附件：只允许管理员。

    不依赖 AuthGuard：无令牌 401，非管理员 403 ADMIN_REQUIRED，
    临时密码未改时拒绝（与写链路同口径）。
    """
    user = None
    if authorization.startswith("Bearer "):
        user = get_user_from_token(authorization[7:], db)
    if user is None:
        raise BusinessError(code=ErrorCode.AUTH_REQUIRED)
    if user.must_change_password:
        raise BusinessError(code=ErrorCode.PASSWORD_CHANGE_REQUIRED)
    if user.role != UserRole.ADMIN:
        raise BusinessError(code=ErrorCode.ADMIN_REQUIRED)
    return user.username


def _open_readonly(db_path):
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def _backup_db(db_path: str, backup_path: str):
    """只读打开现有账库，源文件不存在时禁止自动新建。"""
    with closing(_open_readonly(db_path)) as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)


def _verify_db(db_path: str) -> bool:
    """快照必须能通过正式启动时的表、列、视图和写保护检查。"""
    engine = create_engine("sqlite://", creator=lambda: _open_readonly(db_path))
    try:
        with engine.connect() as connection:
            if connection.exec_driver_sql("PRAGMA integrity_check").all() != [("ok",)]:
                return False
        verify_schema_matches_models(engine)
        return True
    except SchemaMismatchError:
        return False
    finally:
        engine.dispose()


# 兼容按周命名的历史备份。清理只识别本系统生成的压缩包。
_BACKUP_NAME = re.compile(r"\d{4}-W\d{2}_(?:\d{6}|\d{8}_\d{6}_[a-f0-9]{32})\.zip")
_publish_lock = Lock()


def _archives():
    return sorted(Path(BACKUP_ROOT).glob("*.zip"),
                  key=lambda z: (z.stat().st_mtime_ns, z.name), reverse=True)


@router.post("/hot")
def hot_backup(operator: str = Depends(require_admin)):
    """快照与压缩包均在独立临时目录生成，校验完整后再发布。"""
    try:
        root = Path(BACKUP_ROOT)
        root.mkdir(parents=True, exist_ok=True)
        label = datetime.now().strftime("%Y-W%W_%Y%m%d_%H%M%S")
        target = root / f"{label}_{uuid4().hex}.zip"
        with TemporaryDirectory(dir=root) as temp:
            snapshot = Path(temp) / "snapshot"
            snapshot.mkdir()
            # 校验 SQLite 时可能产生临时日志，归档只取独立快照主文件。
            db_backup = Path(temp) / "inventory.db"
            _backup_db(DB_PATH, str(db_backup))
            if not _verify_db(str(db_backup)):
                raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message="备份验证失败，数据库完整性检查未通过")
            for folder, name in ((UPLOADS_DIR, "uploads"), (PDFS_DIR, "pdfs")):
                if os.path.exists(folder):
                    shutil.copytree(folder, snapshot / name)

            staged = Path(temp) / "archive.zip"
            with zipfile.ZipFile(staged, "x", zipfile.ZIP_DEFLATED) as archive:
                archive.write(db_backup, "inventory.db")
                for path in snapshot.rglob("*"):
                    if path.is_file():
                        archive.write(path, path.relative_to(snapshot))
            with zipfile.ZipFile(staged) as archive:
                if archive.testzip() is not None:
                    raise zipfile.BadZipFile("备份内容校验未通过")
            zip_size = staged.stat().st_size / 1024
            with _publish_lock:
                previous = [z for z in _archives() if _BACKUP_NAME.fullmatch(z.name)]
                staged.replace(target)
                for old_zip in previous[MAX_BACKUPS - 1:]:
                    old_zip.unlink(missing_ok=True)
        return {
            "status": "ok",
            "backup_file": target.name,
            "size_kb": round(zip_size, 1),
            "message": f"热备份完成: {target.name} ({zip_size:.1f}KB)"
        }
    except BusinessError:
        raise
    except Exception:
        raise BusinessError(code=ErrorCode.INTERNAL_ERROR, message="热备份失败")


@router.get("/list")
def list_backups(operator: str = Depends(require_admin)):
    """列出所有已有备份"""
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    with _publish_lock:
        zips = _archives()
        return [
            {
                "filename": z.name,
                "size_kb": round(z.stat().st_size / 1024, 1),
                "created_at": datetime.fromtimestamp(z.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            }
            for z in zips
        ]


@router.get("/download/{filename}")
def download_backup(filename: str, operator: str = Depends(require_admin)):
    """下载指定备份文件"""
    file_path = os.path.join(BACKUP_ROOT, filename)
    if not os.path.exists(file_path):
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND, data={"order_type": "备份文件", "order_id": filename})
    # 防路径穿越
    if not os.path.realpath(file_path).startswith(os.path.realpath(BACKUP_ROOT)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "非法路径"})
    return FileResponse(file_path, filename=filename, media_type="application/zip")
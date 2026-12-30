"""Two-phase offline recovery into a distinct new workspace. No in-place restore."""
from contextlib import closing
from dataclasses import asdict, dataclass
from hashlib import file_digest, sha256
from pathlib import Path
import json
import os
import re
import shutil
import sqlite3
import stat
from uuid import uuid4
import zipfile

from instance_identity import workspace_id_for
from ledger_identity import valid_ledger_uid
from workspace import get_workspace_root
from workspace_seal import (
    OfflineActivation, WorkspaceSealError, _connect, _read_epoch, acquire_runtime_authority,
    finalize_offline_activation, migrate_approved_offline_copy, prepare_offline_activation, seal_offline_copy,
)

_PLAN = ".verified-restore-copy.json"
_MAX_ARCHIVE_FILES = 100_000
_MAX_EXPANDED_BYTES = 20 * 1024 ** 3
_SHA = re.compile(r"[0-9a-f]{64}")
_REJECT_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


@dataclass(frozen=True)
class RecoveryCopy:
    restoration_id: str
    original_epoch: str | None
    restore_epoch: str
    target_workspace_id: str
    archive_sha256: str
    sealed_db_sha256: str
    originals_sha256: str
    kept_original_files: int
    legacy_originals_to_review: int


def _hash(path):
    if path.is_symlink() or not path.is_file():
        raise WorkspaceSealError("恢复文件必须是已核对的普通文件。")
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def _receipt(receipt):
    return sha256(json.dumps(asdict(receipt), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _portable_parts(name):
    parts = name.split("/")
    if (len(parts) > 12 or any(not part or part in {".", ".."} or part.rstrip(". ") != part
            or part.split(".", 1)[0].upper() in _REJECT_NAMES
            or any(ord(ch) < 32 or ch in '<>:"\\|?*' for ch in part) for part in parts)):
        raise WorkspaceSealError("备份路径不能安全地移至新工作区。")
    return tuple(parts)


def _zip_records(archive):
    records = []
    names = set()
    for item in archive.infolist():
        if len(names) >= _MAX_ARCHIVE_FILES or item.filename != item.orig_filename:
            raise WorkspaceSealError("备份文件数量或原始路径无法核实。")
        if item.is_dir():
            parts = _portable_parts(item.filename[:-1])
            if parts[0] not in {"uploads", "pdfs"}:
                raise WorkspaceSealError("备份包含非原件目录。")
            continue
        parts = _portable_parts(item.filename)
        kind = stat.S_IFMT(item.external_attr >> 16)
        if (kind not in (0, stat.S_IFREG) or (parts != ("inventory.db",)
                and (parts[0] not in {"uploads", "pdfs"} or len(parts) < 2))):
            raise WorkspaceSealError("备份包含未核实的类型、文件或外部链接。")
        folded = tuple(part.casefold() for part in parts)
        if folded in names:
            raise WorkspaceSealError("备份含重名文件，不能推测应保留哪一份。")
        names.add(folded)
        records.append((parts, item))
    if sum(parts == ("inventory.db",) for parts, _ in records) != 1:
        raise WorkspaceSealError("备份缺少唯一的账务数据库。")
    if any(parts[:idx] in names for parts in names for idx in range(1, len(parts))):
        raise WorkspaceSealError("备份的文件与目录同名，必须先核实。")
    if len(records) > _MAX_ARCHIVE_FILES or sum(item.file_size for _, item in records) > _MAX_EXPANDED_BYTES:
        raise WorkspaceSealError("恢复包超出独立校验范围；请保持原备份并联系管理员。")
    return records


def _verify_originals(root, db_path):
    """已登记原件逐条核路径/所有者及原指纹；无法确认的旧路径保留原件、计数待核。"""
    pending = 0
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for table, directory, digest_column in (
            ("business_image_attachments", ("uploads", "images"), "legacy_digest"),
            ("business_pdf_originals", ("pdfs",), "digest"),
        ):
            rows = db.execute(
                f"SELECT i.ledger_uid,i.stored_name,i.{digest_column},a.ledger_uid "
                f"FROM {table} i LEFT JOIN accounts a ON a.id=i.account_id"
            )
            for uid, stored, expected, actual_uid in rows:
                if not valid_ledger_uid(uid) or uid != actual_uid or len(_portable_parts(stored)) != 1:
                    raise WorkspaceSealError("备份内已登记原件与实际账套代际不符。")
                actual = _hash(root.joinpath(*directory, uid, stored))
                if expected is not None and actual != expected:
                    raise WorkspaceSealError("备份内已登记原件的实际指纹不符，不允许启用。")
        rows = db.execute(
            "SELECT i.file_path,i.file_sha256,a.ledger_uid FROM invoice_intakes i "
            "LEFT JOIN accounts a ON a.id=i.account_id WHERE i.file_path IS NOT NULL"
        )
        for reference, expected, uid in rows:
            if not reference.startswith("owned-intake:"):
                pending += 1
                continue
            parts = _portable_parts(reference.removeprefix("owned-intake:"))
            if len(parts) != 2 or not valid_ledger_uid(uid) or parts[0] != uid or not expected:
                raise WorkspaceSealError("备份内收件原件未能核实真实归属。")
            if _hash(root.joinpath("pdfs", *parts)) != expected:
                raise WorkspaceSealError("备份内收件原件指纹不符。")
        # 旧业务直接引用的路径只作待核线索，不把文件名猜作原单/所属关系。
        if any(c[1] == "pdf_path" for c in db.execute("PRAGMA table_info(invoices)")):
            pending += db.execute(
                "SELECT count(*) FROM invoices WHERE pdf_path IS NOT NULL AND pdf_path <> '' "
                "AND pdf_path NOT LIKE 'owned-pdf:%' AND pdf_path NOT LIKE 'owned-intake:%'"
            ).fetchone()[0]
    return pending


def _original_manifest(root):
    entries = []
    for key in ("uploads", "pdfs"):
        folder = root / key
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise WorkspaceSealError("恢复原件目录不可使用链接或其他类型。")
        for file in folder.rglob("*"):
            if file.is_symlink():
                raise WorkspaceSealError("恢复原件不得使用链接。")
            if not file.is_dir():
                entries.append((file.relative_to(root).as_posix(), _hash(file)))
    return sha256(json.dumps(sorted(entries), ensure_ascii=True, separators=(",", ":")).encode()).hexdigest(), len(entries)


def _stage_path(root, activation_id):
    if not valid_ledger_uid(activation_id):
        raise WorkspaceSealError("恢复计划标识不明确。")
    return root / (".restore-stage-" + activation_id + ".sqlite3")


def prepare_approved_copy(archive_path: Path, target_root: Path, *,
                          expected_archive_sha256: str) -> tuple[RecoveryCopy, str]:
    """对明确核对的备份创建待启用的全新副本；从不覆盖或切换活动工作区。"""
    if not isinstance(expected_archive_sha256, str) or not _SHA.fullmatch(expected_archive_sha256):
        raise WorkspaceSealError("请先核对要恢复的准确备份指纹。")
    if archive_path.is_symlink() or not archive_path.is_file():
        raise WorkspaceSealError("请选择已核对的本地备份普通文件。")
    configured = Path(get_workspace_root()).resolve()
    root = target_root.resolve()
    if (root == configured or root.is_relative_to(configured) or configured.is_relative_to(root)
            or root.exists() or target_root.is_symlink()):
        raise WorkspaceSealError("必须使用尚不存在、与当前工作区无包含关系的独立目标。")
    if os.name == "nt" and not root.is_relative_to(Path.home().resolve()):
        raise WorkspaceSealError("Windows 独立恢复副本必须放在当前用户的私人目录。")
    if not root.parent.is_dir():
        raise WorkspaceSealError("独立目标的上级目录必须已存在。")
    with archive_path.open("rb") as handle:
        if file_digest(handle, "sha256").hexdigest() != expected_archive_sha256:
            raise WorkspaceSealError("备份内容与已核对的指纹不一致。")
        handle.seek(0)
        with zipfile.ZipFile(handle) as archive:
            records = _zip_records(archive)
            needed = sum(item.file_size for _, item in records)
            if shutil.disk_usage(root.parent).free <= needed + 64 * 1024 ** 2:
                raise WorkspaceSealError("新目标剩余空间不足，旧账和备份未更改。")
            root.mkdir(mode=0o700)
            # 先放到本次新目录的独立文件；任何失败留待核，不启用也不清理原件。
            stage = _stage_path(root, uuid4().hex)
            for parts, entry in records:
                path = stage if parts == ("inventory.db",) else root.joinpath(*parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry, "r") as source, path.open("xb") as file:
                    shutil.copyfileobj(source, file, length=1 << 20)
                    if file.tell() != entry.file_size:
                        raise WorkspaceSealError("备份展开大小不一致。")
    with _connect(stage, "ro") as source:
        if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise WorkspaceSealError("备份数据库完整性检查未通过。")
        original = _read_epoch(source, required=False)
    plan = prepare_offline_activation(root, expected_current_epoch=None, source_epoch=original, initialize=True)
    prepared = _stage_path(root, plan.id)
    stage.rename(prepared)
    migrate_approved_offline_copy(root, prepared, plan, expected_source_sha256=_hash(prepared))
    pending = _verify_originals(root, prepared)
    seal_offline_copy(root, prepared, plan)
    originals_digest, retained = _original_manifest(root)
    receipt = RecoveryCopy(plan.id, original, plan.epoch, workspace_id_for(root),
                           expected_archive_sha256, _hash(prepared), originals_digest, retained, pending)
    with (root / _PLAN).open("x", encoding="utf-8") as evidence:
        json.dump(asdict(receipt), evidence, ensure_ascii=False, indent=2)
    return receipt, _receipt(receipt)


def activate_approved_isolated_copy(root: Path, *, confirmed_receipt: str) -> RecoveryCopy:
    """明确批准独立副本启用；不接管旧工作区、不改用户默认配置、不允许覆盖已有库。"""
    if root.is_symlink():
        raise WorkspaceSealError("恢复目标不能是链接。")
    root = root.resolve(strict=True)
    configured = Path(get_workspace_root()).resolve()
    if root == configured or root.is_relative_to(configured) or configured.is_relative_to(root):
        raise WorkspaceSealError("不得使用当前工作区作为独立恢复目标。")
    evidence = root / _PLAN
    if evidence.is_symlink() or not evidence.is_file() or evidence.stat().st_size > 4096:
        raise WorkspaceSealError("缺少可核实的副本计划。")
    receipt = RecoveryCopy(**json.loads(evidence.read_text(encoding="utf-8")))
    if receipt.target_workspace_id != workspace_id_for(root) or _receipt(receipt) != confirmed_receipt:
        raise WorkspaceSealError("确认指纹与待启用副本不一致。")
    archive_plan = OfflineActivation(receipt.restoration_id, receipt.original_epoch, receipt.restore_epoch)
    target, stage = root / "inventory.db", _stage_path(root, receipt.restoration_id)
    if target.is_symlink() or target.exists():
        raise WorkspaceSealError("目标已存在数据库；不能覆盖，请保持旧库和临时副本并复核。")
    if _hash(stage) != receipt.sealed_db_sha256 or _original_manifest(root) != (
            receipt.originals_sha256, receipt.kept_original_files):
        raise WorkspaceSealError("待启用数据库或原件自批准以来有变化。")
    # 用文件系统不覆盖的原子创建；不用 replace。异常保留待启用，不能自动开账。
    os.link(stage, target, follow_symlinks=False)
    finalize_offline_activation(root, archive_plan)
    with acquire_runtime_authority(root) as authority:
        if authority.epoch != receipt.restore_epoch:
            raise WorkspaceSealError("恢复批次复核不一致。")
    stage.unlink()  # 仅删除确认后已连接的同一新副本中间文件，不触碰源备份。
    return receipt

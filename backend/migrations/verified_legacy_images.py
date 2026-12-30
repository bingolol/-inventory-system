"""已人工核实的原件迁移；只允许显式离线、未封印的独立还原副本。"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import file_digest, sha256
from pathlib import Path
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from image_utils import ALLOWED_TYPES, IMAGE_BASE_URL, MAX_SIZE
from ledger_identity import new_ledger_uid, valid_ledger_uid
from services.attachments import _ENTITIES, _verify_image
from workspace import get_workspace_root


@dataclass(frozen=True, slots=True)
class ReviewedImage:
    """明确核对后的原账套、原单及原文件，不可由旧URL自行生成。"""

    account_id: int
    ledger_uid: str
    business_type: str
    record_id: int
    original_url: str
    sha256: str


def _plain_name(name):
    return bool(name) and Path(name).name == name and name not in (".", "..") and chr(92) not in name


def _sha(path):
    with path.open("rb") as evidence:
        return file_digest(evidence, "sha256").hexdigest()


def migrate_reviewed_images(staging_root: Path, rows: tuple[ReviewedImage, ...], *,
                            expected_snapshot_sha256: str, approving_admin_id: int) -> list[str]:
    """输入已验证的独立快照和逐项人工来源证明。任何一条不符，整批不采用。

    只适用于第一次离线封印以前的副本。旧文件、本业务记录和旧URL字段全部保留；
    另行保留真实批准清单与原备份。已封印库需要经后续明确的维护代际流程。
    """
    root = staging_root.resolve(strict=True)
    runtime_root = Path(get_workspace_root()).resolve()
    candidate = root / "inventory.db"
    if (staging_root.is_symlink() or root == runtime_root or root.is_relative_to(runtime_root)
            or candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_nlink != 1
            or any((root / (candidate.name + suffix)).exists() for suffix in ("-wal", "-shm", "-journal"))
            or _sha(candidate) != expected_snapshot_sha256):
        raise ValueError("仅可迁移已明确核对的独立快照，不允许使用现用账务库。")
    images = root / "uploads" / "images"
    if images.parent.is_symlink() or images.is_symlink():
        raise ValueError("旧原件必须位于该副本的真实资料目录。")
    created = []
    uncertain = "旧原件归属或原文件指纹无法唯一核实，请保留待核。"
    try:
        with closing(sqlite3.connect(candidate.resolve().as_uri() + "?mode=rw", uri=True)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_workspace_epoch'"
            ).fetchone() is not None:
                raise ValueError("此快照已经封印，不能作为首次迁移副本。")
            if conn.execute("SELECT 1 FROM users WHERE id=? AND role='admin' AND is_active=1",
                            (approving_admin_id,)).fetchone() is None:
                raise ValueError("批准人不是快照中的有效管理员。")
            occupied_targets = set()
            occupied_references = set()
            table_names = tuple(model.__tablename__ for model in _ENTITIES.values()) + ("personal_advances",)
            for witness in rows:
                cls = _ENTITIES.get(witness.business_type)
                if (cls is None or not valid_ledger_uid(witness.ledger_uid)
                        or not re.fullmatch(r"[0-9a-f]{64}", witness.sha256)):
                    raise ValueError(uncertain)
                name = witness.original_url.removeprefix(IMAGE_BASE_URL + "/")
                if not witness.original_url.startswith(IMAGE_BASE_URL + "/") or not _plain_name(name):
                    raise ValueError(uncertain)
                entity_id = (witness.account_id, witness.ledger_uid, witness.business_type, witness.record_id)
                key = (witness.ledger_uid, witness.business_type, witness.record_id)
                if key in occupied_targets or witness.original_url in occupied_references:
                    raise ValueError(uncertain)
                occupied_targets.add(key)
                occupied_references.add(witness.original_url)
                existing = conn.execute(
                    f"SELECT t.image_url FROM {cls.__tablename__} t JOIN accounts a ON a.id=t.account_id "
                    "WHERE a.id=? AND a.ledger_uid=? AND t.id=?",
                    (witness.account_id, witness.ledger_uid, witness.record_id),
                ).fetchone()
                total = sum(conn.execute(
                    f"SELECT count(*) FROM {table_name} WHERE image_url=?", (witness.original_url,)
                ).fetchone()[0] for table_name in table_names)
                if existing != (witness.original_url,) or total != 1:
                    raise ValueError(uncertain)
                if conn.execute(
                    "SELECT 1 FROM business_image_attachments WHERE account_id=? AND ledger_uid=? "
                    "AND entity_kind=? AND entity_id=? AND retired_at IS NULL", entity_id
                ).fetchone() is not None:
                    raise ValueError("该原单已有受控附件，不可自动覆盖。")
                origin = images / name
                if origin.is_symlink() or not origin.is_file() or origin.stat().st_size > MAX_SIZE:
                    raise ValueError(uncertain)
                data = origin.read_bytes()
                media = next((mime for mime, suffix in ALLOWED_TYPES.items()
                              if "." + suffix == origin.suffix.lower()), None)
                if media is None or sha256(data).hexdigest() != witness.sha256:
                    raise ValueError(uncertain)
                _verify_image(data, media)
                opaque = new_ledger_uid()
                folder = images / witness.ledger_uid
                if folder.is_symlink():
                    raise ValueError(uncertain)
                folder.mkdir(parents=True, exist_ok=True)
                destination = folder / (opaque + origin.suffix.lower())
                with destination.open("xb") as output:
                    created.append((opaque, destination))
                    output.write(data)
                conn.execute(
                    "INSERT INTO business_image_attachments(id,account_id,ledger_uid,entity_kind,entity_id,"
                    "uploader_id,filename,mime_type,legacy_ref,legacy_digest,stored_name,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (opaque, *entity_id, approving_admin_id, name, media, witness.original_url,
                     witness.sha256, destination.name, datetime.now().isoformat(sep=" ")),
                )
            conn.commit()
    except Exception:
        for _, path in created:
            path.unlink(missing_ok=True)
        raise
    return [opaque for opaque, _ in created]

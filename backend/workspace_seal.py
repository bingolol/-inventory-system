"""离线恢复原子的工作区权威锁，与备份中账务数据库分别持久。

此模块不启动服务、不迁移旧库、不授权外部调用。正式启用交给明确的离线流程，
服务运行时仅验证已经封印的配对并持有读锁。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
import os
import re
import sqlite3
from uuid import uuid4


_CONTROL = ".inventory-workspace-authority.sqlite3"
_MARKER = "inventory_workspace_epoch"
_EPOCH_PATTERN = re.compile(r"[0-9a-f]{32}")
_RUNTIME_FUNCTION = "inventory_verified_workspace_epoch"
_INSTALL_FUNCTION = "inventory_verified_offline_epoch_change"


class WorkspaceSealError(RuntimeError):
    """工作区配对未核实、正在切换，或尚有进程占用。"""


@dataclass(frozen=True, slots=True)
class OfflineActivation:
    id: str
    source_epoch: str | None
    epoch: str


@dataclass(slots=True)
class RuntimeAuthority:
    database_path: Path
    epoch: str
    _open: bool = True

    def allow_for(self, db_path: str) -> str | None:
        if self._open and Path(db_path).resolve() == self.database_path:
            return self.epoch
        return None


def _epoch(value) -> bool:
    return isinstance(value, str) and _EPOCH_PATTERN.fullmatch(value) is not None


def _db_path(root: Path) -> Path:
    if __package__:
        from .workspace_paths import workspace_db_path
    else:
        from workspace_paths import workspace_db_path
    selected = Path(workspace_db_path(root.resolve()))
    if selected.is_symlink():
        raise WorkspaceSealError("拒绝将恢复批次绑定到符号链接数据库。")
    return selected


@contextmanager
def _connect(path: Path, mode: str):
    if path.is_symlink():
        raise WorkspaceSealError("恢复批次控制文件不能是符号链接。")
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode,
                                     uri=True, timeout=0.3, isolation_level=None)
    except sqlite3.Error as error:
        raise WorkspaceSealError("无法读取工作区恢复批次。请核对工作区，不要覆盖数据库。") from error
    try:
        yield connection
    finally:
        connection.close()


def _lock_offline(connection) -> None:
    try:
        connection.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as error:
        raise WorkspaceSealError("工作区仍在使用，关闭软件和助手后才能切换。") from error


def _control_row(connection):
    try:
        if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise WorkspaceSealError("工作区权威锁的存储模式不符，不能启动或切换。")
        row = connection.execute(
            "SELECT active_epoch,pending_id,source_epoch,pending_epoch FROM workspace_authority WHERE id=1"
        ).fetchone()
    except sqlite3.Error as error:
        raise WorkspaceSealError("工作区权威文件结构未核实，不能启动或切换。") from error
    if row is None:
        raise WorkspaceSealError("工作区未封印，需经离线确认。")
    return row


def _control_prepare_new(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as error:
        raise WorkspaceSealError("不能隐式重置已经存在的工作区权威文件。") from error
    os.close(descriptor)
    with _connect(path, "rw") as con:
        con.executescript(
            "PRAGMA journal_mode=DELETE;"
            "CREATE TABLE workspace_authority ("
            "id INTEGER PRIMARY KEY CHECK(id=1),active_epoch TEXT,pending_id TEXT,"
            "source_epoch TEXT,pending_epoch TEXT);"
            "INSERT INTO workspace_authority (id) VALUES (1);"
        )


def prepare_offline_activation(root: Path, *, expected_current_epoch: str | None,
                               source_epoch: str | None, initialize=False) -> OfflineActivation:
    """T9 在确认路径和副本后声明待切换；运行中的HTTP/MCP共享锁会拦截准备。"""
    root = root.resolve(strict=True)
    if source_epoch is not None and not _epoch(source_epoch):
        raise WorkspaceSealError("来源库批次不明确，不能准备切换。")
    path = root / _CONTROL
    if initialize:
        if expected_current_epoch is not None:
            raise WorkspaceSealError("现有工作区不能按新工作区初始化。")
        _control_prepare_new(path)
    plan = OfflineActivation(uuid4().hex, source_epoch, uuid4().hex)
    with _connect(path, "rw") as con:
        _lock_offline(con)
        current, pending, _, _ = _control_row(con)
        if pending is not None or current != expected_current_epoch:
            raise WorkspaceSealError("恢复目标已有待处理操作或不是确认时的批次。")
        con.execute("UPDATE workspace_authority SET pending_id=?, source_epoch=?, pending_epoch=? WHERE id=1",
                    (plan.id, plan.source_epoch, plan.epoch))
        con.commit()
    return plan


def _seal_manifest(connection) -> dict[str, str]:
    from sqlalchemy.dialects.sqlite import dialect

    # quote_identifier (not conditional quote) preserves exactly the historical
    # double-quoted SQLite trigger text, including escaped internal quotes.
    quote_identifier = dialect().identifier_preparer.quote_identifier
    table_names = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
    )]
    guards = {}
    for table in table_names:
        if table == _MARKER:
            continue
        for operation in ("insert", "update", "delete"):
            name = f"workspace_epoch_{operation}_{table}"
            guards[name] = (
                f"CREATE TRIGGER {quote_identifier(name)} BEFORE {operation.upper()} ON {quote_identifier(table)} "
                f"WHEN NOT EXISTS (SELECT 1 FROM {_MARKER} WHERE id=1 AND epoch={_RUNTIME_FUNCTION}()) "
                "BEGIN SELECT RAISE(ABORT, 'workspace epoch not verified'); END"
            )
    for operation in ("insert", "update", "delete"):
        name = f"workspace_epoch_{operation}_marker"
        test = (f" WHEN OLD.id IS NOT NEW.id OR {_INSTALL_FUNCTION}(OLD.epoch, NEW.epoch) IS NOT 1"
                if operation == "update" else "")
        guards[name] = (f"CREATE TRIGGER {quote_identifier(name)} BEFORE {operation.upper()} ON {_MARKER}{test} "
                        "BEGIN SELECT RAISE(ABORT, 'workspace marker is sealed'); END")
    return guards


def _read_epoch(connection, *, required: bool):
    marker = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_MARKER,)
    ).fetchone()
    row = connection.execute("SELECT epoch FROM inventory_workspace_epoch WHERE id=1").fetchone() if marker else None
    if row is None and not required and not marker:
        return None
    if row is None or not _epoch(row[0]):
        raise WorkspaceSealError("账务库恢复批次缺失或不合法。")
    installed = dict(connection.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    if any(installed.get(name) != sql for name, sql in _seal_manifest(connection).items()):
        raise WorkspaceSealError("账务库的恢复写封印不完整。")
    return row[0]


def _check_plan(con, plan: OfflineActivation) -> None:
    if _control_row(con)[1:] != (plan.id, plan.source_epoch, plan.epoch):
        raise WorkspaceSealError("待恢复副本与当前准备的操作不一致。")


def _snapshot_sha256(candidate: Path) -> str:
    with candidate.open("rb") as snapshot:
        return file_digest(snapshot, "sha256").hexdigest()


def migrate_approved_offline_copy(root: Path, candidate: Path, plan: OfflineActivation, *,
                                  expected_source_sha256: str) -> str:
    """显式批准的独立副本升级。不安装、不替换、不启动当前账务库。

    restore控制文件必须已处于该次待切换；软件/MCP先退出。失败保留待切换，
    原库及备份保持原样，不能把失败副本安装。调用者在核对实际业务增量、附件
    与回退前继续使用已有的 seal_offline_copy 和明确安装/复核流程。
    """
    from sqlalchemy import URL
    from database import _import_model_modules, _make_engine, run_schema_migrations, verify_schema_matches_models
    from migrations import tax_declaration_versions

    root = root.resolve(strict=True)
    if (candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_nlink != 1
            or candidate.resolve().parent != root or not re.fullmatch(
                r"\.restore-stage-[0-9a-f]{32}\.sqlite3", candidate.name)
            or candidate.resolve() == _db_path(root)
            or any(Path(str(candidate) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
            or _snapshot_sha256(candidate) != expected_source_sha256):
        raise WorkspaceSealError("恢复升级必须使用已核对、无活动日志的独立副本。")
    with _connect(root / _CONTROL, "rw") as control:
        _lock_offline(control)
        _check_plan(control, plan)
        with _connect(candidate, "ro") as source:
            if _read_epoch(source, required=False) != plan.source_epoch:
                raise WorkspaceSealError("恢复副本的来源批次与已批准批次不一致。")
        _import_model_modules()
        authority = RuntimeAuthority(candidate.resolve(), plan.source_epoch) if plan.source_epoch else None
        engine = _make_engine(URL.create("sqlite", database=str(candidate.resolve())),
                              runtime_authority=authority)
        try:
            # 三税旧整表唯一不是普通补列：有写入历史时必须先通过专门的保全迁移。
            from database import set_maintenance_mode
            set_maintenance_mode(True)
            try:
                tax_declaration_versions.run(engine)
            finally:
                set_maintenance_mode(False)
            run_schema_migrations(engine)
            with _connect(candidate, "rw") as staged:
                staged.execute("BEGIN IMMEDIATE")
                if authority is not None:
                    # 专门旧表重建/新表登记后恢复相同的写封印。一律拒绝已安装定义不一致，
                    # 不修改历史会计触发器，也不关闭任何身份守卫来演练旧程序。
                    installed = dict(staged.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
                    for name, statement in _seal_manifest(staged).items():
                        if installed.get(name) is None:
                            staged.execute(statement)
                        elif installed[name] != statement:
                            raise WorkspaceSealError("恢复副本已有写封印与已批准定义不一致。")
                    if _read_epoch(staged, required=True) != plan.source_epoch:
                        raise WorkspaceSealError("无法验证迁移后仍保留的原写封印。")
                if (staged.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or staged.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise WorkspaceSealError("恢复副本完整性或原单关系未通过检查。")
                staged.commit()
            verify_schema_matches_models(engine)
            with engine.connect() as connection:
                if tax_declaration_versions.schema_problems(connection):
                    raise WorkspaceSealError("恢复副本未通过税务活动版本的结构复核。")
        finally:
            engine.dispose()
            if authority is not None:
                authority._open = False
    return _snapshot_sha256(candidate)


def seal_offline_copy(root: Path, candidate: Path, plan: OfflineActivation) -> None:
    """只给已确认的独立副本盖批次；不许用此函数改当前业务数据库。"""
    if candidate.is_symlink() or candidate.resolve() == _db_path(root):
        raise WorkspaceSealError("必须先在独立副本上封印，不能原地修改现用数据库。")
    with _connect(root / _CONTROL, "ro") as control:
        control.execute("BEGIN")
        _check_plan(control, plan)
        with _connect(candidate, "rw") as con:
            con.execute("BEGIN IMMEDIATE")
            if _read_epoch(con, required=False) != plan.source_epoch:
                raise WorkspaceSealError("副本来源与准备时核对的恢复批次不一致。")
            if plan.source_epoch is None:
                con.execute("CREATE TABLE inventory_workspace_epoch "
                            "(id INTEGER PRIMARY KEY CHECK(id=1),epoch TEXT NOT NULL)")
                con.execute("INSERT INTO inventory_workspace_epoch (id,epoch) VALUES (1,?)", (plan.epoch,))
                for sql in _seal_manifest(con).values():
                    con.execute(sql)
            else:
                con.create_function(_INSTALL_FUNCTION, 2, lambda old, new:
                                    int((old, new) == (plan.source_epoch, plan.epoch)))
                con.execute("UPDATE inventory_workspace_epoch SET epoch=? WHERE id=1", (plan.epoch,))
            if _read_epoch(con, required=True) != plan.epoch:
                raise WorkspaceSealError("封印后的副本批次复核未通过。")
            con.commit()


def finalize_offline_activation(root: Path, plan: OfflineActivation) -> None:
    """经 T9 验证与安装后才能解除待切换标志；中断时继续拒绝启动。"""
    with _connect(root / _CONTROL, "rw") as control:
        _lock_offline(control)
        _check_plan(control, plan)
        with _connect(_db_path(root), "ro") as business:
            business.execute("BEGIN")
            if _read_epoch(business, required=True) != plan.epoch:
                raise WorkspaceSealError("当前安装的账务库不是已核对的恢复副本。")
        control.execute("UPDATE workspace_authority SET active_epoch=?,pending_id=NULL,"
                        "source_epoch=NULL,pending_epoch=NULL WHERE id=1", (plan.epoch,))
        control.commit()


def cancel_uninstalled_activation(root: Path, plan: OfflineActivation) -> None:
    """只在旧已封印库仍是现用库时允许显式放弃；不能抹掉已装入的批次或新业务。"""
    with _connect(root / _CONTROL, "rw") as control:
        _lock_offline(control)
        _check_plan(control, plan)
        original = _control_row(control)[0]
        if not _epoch(original):
            raise WorkspaceSealError("首次初始化不能按原工作区回退，请核对独立副本。")
        with _connect(_db_path(root), "ro") as business:
            business.execute("BEGIN")
            if _read_epoch(business, required=True) != original:
                raise WorkspaceSealError("恢复副本可能已安装，不能取消或覆盖，请先核对原业务。")
        control.execute("UPDATE workspace_authority SET pending_id=NULL,source_epoch=NULL,"
                        "pending_epoch=NULL WHERE id=1")
        control.commit()


def restore_identity_epoch(root: Path) -> str | None:
    """只读发布已激活批次；仅不存在控制库时返回 None，待处理不冒充旧批次。"""
    control_path = root / _CONTROL
    if not control_path.exists():
        return None
    with _connect(control_path, "ro") as control:
        epoch, pending, _, _ = _control_row(control)
        if pending is not None or not _epoch(epoch):
            raise WorkspaceSealError("工作区恢复未完成，请先核对后再打开账务。")
        return epoch


@contextmanager
def acquire_runtime_authority(root: Path):
    """验证办账权威以后保持共享控制锁，直到本服务或MCP退出。"""
    with _connect(root / _CONTROL, "ro") as control:
        control.execute("BEGIN")
        epoch, pending, _, _ = _control_row(control)
        if pending is not None or not _epoch(epoch):
            raise WorkspaceSealError("工作区恢复未完成，暂不能打开账务。")
        path = _db_path(root)
        with _connect(path, "ro") as business:
            business.execute("BEGIN")
            if _read_epoch(business, required=True) != epoch:
                raise WorkspaceSealError("控制记录和账务库的恢复批次不一致。")
        grant = RuntimeAuthority(path, epoch)
        try:
            yield grant
        finally:
            grant._open = False


def bind_sqlite_writer(connection, db_path: str, authority: RuntimeAuthority | None) -> None:
    """仅由已取得了运行权威的实际连接工厂为物理业务连接添加合法功能。"""
    approved = authority.allow_for(db_path) if authority else None
    connection.create_function(_RUNTIME_FUNCTION, 0,
                               lambda: approved if authority and authority._open else None)

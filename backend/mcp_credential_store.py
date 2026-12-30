"""Windows current-user storage for MCP pairing secrets.

No browser/CLI config, business backup, plaintext file, or fallback credential.
DPAPI protects against a different OS user, not another process of the same user.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
from ctypes import wintypes


class McpCredentialStoreError(RuntimeError):
    """Safe, credential-free diagnostic for the caller."""


_HEX_32 = re.compile(r"[0-9a-f]{32}")
_HEX_64 = re.compile(r"[0-9a-f]{64}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_BLOB = 8192
_NO_UI = 0x1  # CRYPTPROTECT_UI_FORBIDDEN; deliberately no LOCAL_MACHINE flag.


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _windows_only() -> None:
    if os.name != "nt":
        raise McpCredentialStoreError("本机尚无受支持的安全助手凭据存储，不能创建配对。")


def _ids(workspace_id: str, pairing_id: str) -> None:
    if not isinstance(workspace_id, str) or not _HEX_64.fullmatch(workspace_id):
        raise McpCredentialStoreError("配对工作区标识无效。")
    if not isinstance(pairing_id, str) or not _HEX_32.fullmatch(pairing_id):
        raise McpCredentialStoreError("配对标识无效。")


def _credential_root() -> Path:
    # Windows Known Folder, not a path from browser/env/AI request.
    _windows_only()
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)
    fn = shell.SHGetKnownFolderPath
    fn.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    fn.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    folderid = (ctypes.c_ubyte * 16).from_buffer_copy(
        uuid.UUID("F1B32785-6FBA-4FCF-9D55-7B8E7F157091").bytes_le
    )  # FOLDERID_LocalAppData
    out = ctypes.c_void_p()
    try:
        if fn(ctypes.byref(folderid), 0, None, ctypes.byref(out)) != 0 or not out.value:
            raise McpCredentialStoreError("不能取得当前Windows用户的安全存储位置。")
        return Path(ctypes.wstring_at(out)) / "Qiaoyou" / "Inventory" / "mcp-credentials-v1"
    finally:
        if out.value:
            ole.CoTaskMemFree(out)


def _path(workspace_id: str, pairing_id: str) -> Path:
    _windows_only()
    _ids(workspace_id, pairing_id)
    return _credential_root() / workspace_id / (pairing_id + ".dpapi")


def _entropy(workspace_id: str, pairing_id: str) -> bytes:
    return hashlib.sha256(("qiaoyou-inventory:mcp:v1:" + workspace_id + ":" + pairing_id).encode("ascii")).digest()


def _blob(data: bytes):
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return buffer, _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))


def _crypt(data: bytes, entropy: bytes, *, protect: bool) -> bytes:
    _windows_only()
    input_buffer, source = _blob(data)
    entropy_buffer, salt = _blob(entropy)
    result = _Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        if not fn(ctypes.byref(source), None, ctypes.byref(salt), None, None, _NO_UI, ctypes.byref(result)):
            raise McpCredentialStoreError("Windows无法保护或读取该助手配对，请在原设备重新授权。")
        if not result.pbData or not 0 < result.cbData <= _MAX_BLOB:
            raise McpCredentialStoreError("助手凭据数据格式无效。")
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.memset(input_buffer, 0, len(data))
        ctypes.memset(entropy_buffer, 0, len(entropy))
        if result.pbData:
            # Especially important for decrypted native memory; never emit raw contents.
            ctypes.memset(result.pbData, 0, result.cbData)
            kernel.LocalFree(ctypes.cast(result.pbData, ctypes.c_void_p))


def _checked_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise McpCredentialStoreError("助手凭据文件位置不受支持，请重新配对。")
    if not 0 < info.st_size <= _MAX_BLOB:
        raise McpCredentialStoreError("助手凭据文件无效，请重新配对。")


def save_device_secret(workspace_id: str, pairing_id: str, secret: str) -> None:
    """Atomically create one encrypted, current-user credential; never replace another grant."""
    path = _path(workspace_id, pairing_id)
    if not isinstance(secret, str) or not _SECRET.fullmatch(secret):
        raise McpCredentialStoreError("助手设备凭据格式无效。")
    encrypted = _crypt(secret.encode("ascii"), _entropy(workspace_id, pairing_id), protect=True)
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".mcp-", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(encrypted)
            file.flush()
            os.fsync(file.fileno())
        # On Windows os.rename fails rather than overwrites an existing destination.
        # Same-directory rename publishes only complete DPAPI bytes.
        os.rename(temporary, path)
        temporary = None
    except OSError:
        raise McpCredentialStoreError("未能安全保存助手配对，请取消本次申请后重试。") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_device_secret(workspace_id: str, pairing_id: str) -> str:
    path = _path(workspace_id, pairing_id)
    try:
        _checked_file(path)
        with path.open("rb") as file:
            encrypted = file.read(_MAX_BLOB + 1)
        if not 0 < len(encrypted) <= _MAX_BLOB:
            raise McpCredentialStoreError("助手凭据文件无效，请重新配对。")
        raw = _crypt(encrypted, _entropy(workspace_id, pairing_id), protect=False)
        secret = raw.decode("ascii")
    except (OSError, UnicodeError):
        raise McpCredentialStoreError("找不到可用的本机配对凭据，请在桌面应用重新授权。") from None
    if not _SECRET.fullmatch(secret):
        raise McpCredentialStoreError("助手凭据格式无效，请重新配对。")
    return secret


def delete_device_secret(workspace_id: str, pairing_id: str) -> None:
    path = _path(workspace_id, pairing_id)
    try:
        if path.is_symlink():
            raise McpCredentialStoreError("助手凭据文件位置不受支持。")
        path.unlink(missing_ok=True)
    except OSError:
        raise McpCredentialStoreError("未能移除本机助手凭据；服务器撤权仍须生效。") from None

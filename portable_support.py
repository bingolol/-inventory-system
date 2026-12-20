"""单文件版的专用运行资源；不改变账套选择或初始化规则。"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile


RUNTIME_EXE = "msedgewebview2.exe"
MCP_EXE = "inventory-mcp.exe"
MANIFEST = "manifest.json"
PE_X64 = 0x8664


def print_status(message: str) -> None:
    """可重定向的构建日志：保留目标编码，无法表示的字符以转义记录。"""
    try:
        print(message)
    except UnicodeEncodeError as exc:
        encoding = getattr(sys.stdout, "encoding", None) or exc.encoding
        print(message.encode(encoding, errors="backslashreplace").decode(encoding))


def configure_cli_output() -> None:
    """保护 argparse 和入口错误在 Windows 旧代码页下的重定向输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


def require_x64_exe(path: Path) -> None:
    """要求真实 Windows x64 PE，避免把 x86/ARM64 运行时混进 x64 包。"""
    try:
        with path.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise ValueError("DOS header")
            stream.seek(0x3C)
            offset, = struct.unpack("<I", stream.read(4))
            stream.seek(offset)
            if stream.read(4) != b"PE\0\0":
                raise ValueError("PE signature")
            machine, = struct.unpack("<H", stream.read(2))
            if machine != PE_X64:
                raise ValueError("PE machine")
    except (OSError, ValueError, struct.error) as exc:
        raise RuntimeError(f"不是有效的 Windows x64 可执行文件：{path.name}") from exc


def check_runtime(dirpath: Path) -> Path:
    """接受完整、解压后的 Fixed Version 目录，不接受 Evergreen 安装器。"""
    runtime = dirpath.resolve(strict=True)
    if not runtime.is_dir():
        raise RuntimeError("需提供解压后的 WebView2 固定版目录。")
    require_x64_exe(runtime / RUNTIME_EXE)
    missing = [name for name in ("msedge.dll", "icudtl.dat") if not (runtime / name).is_file()]
    if not (runtime / "locales").is_dir():
        missing.append("locales")
    if missing:
        raise RuntimeError(f"WebView2 固定版不完整，缺少：{', '.join(missing)}")
    # PyInstaller 封装需要真实文件，不追随把机器其他目录带进包的链接。
    for item in runtime.rglob("*"):
        attrs = getattr(item.lstat(), "st_file_attributes", 0)
        if item.is_symlink() or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError(f"WebView2 固定版目录中不应有链接：{item.name}")
        if any(part.lower() in {".db", ".sqlite", ".sqlite3", ".bak", ".backup"}
               for part in item.suffixes):
            raise RuntimeError(f"WebView2 固定版目录中有无关文件：{item.name}")
    return runtime


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_renderer(bundle: Path) -> Path | None:
    """仅单文件版启用随包 WebView2；正常安装版继续使用现有渲染入口。"""
    marker = bundle / "portable" / MANIFEST
    if not marker.is_file():
        return None
    runtime = marker.parent / "webview2"
    if not (runtime / RUNTIME_EXE).is_file():
        raise RuntimeError("单文件版的内置 WebView2 不完整，请重新取得程序。")
    if sys.platform != "win32":
        raise RuntimeError("此单文件版仅支持 Windows x64。")
    # 微软 Fixed Version 120+ 在 Windows 10 的 AppContainer 需要 RX。
    # 只触及 PyInstaller 本次解包的运行时目录，不更改账本/用户目录权限。
    if sys.getwindowsversion().build < 22000:
        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        subprocess.run(
            [str(system32 / "icacls.exe"), str(runtime), "/grant",
             "*S-1-15-2-2:(OI)(CI)(RX)", "*S-1-15-2-1:(OI)(CI)(RX)"],
            check=True, capture_output=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return runtime


def cache_mcp(bundle: Path, workspace_root: Path) -> Path:
    """保留独立 stdio 程序。按版本内容存放，不替换在用旧版，也不自动联网或启动。"""
    packaged = bundle / "portable"
    manifest = json.loads((packaged / MANIFEST).read_text(encoding="utf-8"))
    digest = manifest["mcp_sha256"]
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise RuntimeError("内置 MCP 的校验值无效。")
    source = packaged / MCP_EXE
    target_dir = workspace_root / "portable-mcp" / digest
    target = target_dir / MCP_EXE
    if target.is_file() and sha256_file(target) == digest:
        return target
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mcp-stage-", dir=target_dir) as tempdir:
        staged = Path(tempdir) / MCP_EXE
        shutil.copyfile(source, staged)
        if sha256_file(staged) != digest:
            raise RuntimeError("内置 MCP 文件损坏，未发布到工作区。")
        os.replace(staged, target)
    return target

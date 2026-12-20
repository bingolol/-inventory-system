"""进销存管理系统 - 一键构建脚本

功能：
1. 构建前端 (npm run build)
2. 创建数据库模板
3. 运行 PyInstaller 打包
4. 创建安装脚本（含桌面快捷方式）

使用方法：
    python build.py
"""

import json
import os
import platform
import sys
import subprocess
import shutil
import tempfile
from pathlib import Path

from portable_support import (
    MANIFEST, RUNTIME_EXE, check_runtime, configure_cli_output, print_status,
    require_x64_exe, sha256_file,
)

ROOT = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.join(ROOT, 'frontend')
BACKEND = os.path.join(ROOT, 'backend')
DIST = os.path.join(ROOT, 'dist', '进销存管理系统')

APP_EXE_NAME = '进销存.exe'
PORTABLE_DIST = Path(ROOT) / 'dist-portable'

# MCP 服务器独立 exe（stdio 传输，AI 工具通过 mcpServers 启动）
MCP_EXE_NAME = 'inventory-mcp.exe'
MCP_EXE = os.path.join(ROOT, 'dist', MCP_EXE_NAME)


def _build_subprocess_env(env=None, *, encoding=None):
    """让子 Python 的构建日志遵循父端代码页，但中文不能令真正的构建失败。"""
    actual = dict(os.environ if env is None else env)
    charset = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    actual["PYTHONIOENCODING"] = f"{charset}:backslashreplace"
    return actual


def run(cmd, cwd=None, check=True):
    """执行命令并实时输出"""
    print_status(f"\n>>> {cmd}")
    result = subprocess.run(
        cmd, shell=True, cwd=cwd, check=check,
        stdout=sys.stdout, stderr=sys.stderr, env=_build_subprocess_env(),
    )
    return result


def normalize_dist_line_endings():
    """把前端产物的换行统一成 LF

    Vite 在 Windows 上生成的 index.html 是 CRLF。仓库开着 core.autocrlf=true，
    `git diff --check` 会把 CRLF 的每一行当成「行尾空白」，导致每次重建前端后
    提交都被 pre-commit 拦下。产物要入库（桌面端打包需要），所以构建时就把
    换行规范成 LF，而不是每次提交前手工修。
    """
    dist_dir = os.path.join(FRONTEND, 'dist')
    changed = 0
    for path in Path(dist_dir).rglob('*'):
        if not path.is_file() or path.suffix.lower() not in ('.html', '.css', '.js', '.json', '.svg'):
            continue
        raw = path.read_bytes()
        if b'\r\n' not in raw:
            continue
        path.write_bytes(raw.replace(b'\r\n', b'\n'))
        changed += 1
    if changed:
        print_status(f"[OK] 已把 {changed} 个前端产物的换行规范为 LF")


def build_frontend():
    """构建前端"""
    print_status("\n" + "=" * 50)
    print_status("步骤 1/4: 构建前端...")
    print_status("=" * 50)

    # 检查 node_modules
    if not os.path.exists(os.path.join(FRONTEND, 'node_modules')):
        print_status("安装前端依赖...")
        run("npm install", cwd=FRONTEND)

    # 构建
    run("npm run build", cwd=FRONTEND)

    dist_dir = os.path.join(FRONTEND, 'dist')
    if not os.path.exists(dist_dir):
        print_status(f"[错误] 前端构建失败，{dist_dir} 不存在")
        sys.exit(1)
    normalize_dist_line_endings()
    print_status("[OK] 前端构建完成")


def create_db_template():
    """创建空数据库模板（首次安装时使用）

    模板必须是**空库**：打包版首启把它复制成工作区库，再由网页建首个管理员。
    从开发库 backend/inventory.db 复制会把开发环境的账号与账本一起发出去，
    用户首启即被判成「已初始化」，注册入口直接关闭（#403）。
    所以模板一律在临时工作区里跑 init_db() 现造，不读、不改开发库。
    """
    print_status("\n" + "=" * 50)
    print_status("步骤 2/4: 创建数据库模板...")
    print_status("=" * 50)

    template_path = os.path.join(BACKEND, 'inventory.db.template')
    workdir = tempfile.mkdtemp(prefix='inventory-template-')
    try:
        script = os.path.join(workdir, 'make_template.py')
        with open(script, 'w', encoding='utf-8') as f:
            f.write(
                "import os, sys\n"
                f"os.environ['INVENTORY_WORKSPACE'] = {workdir!r}\n"
                f"sys.path.insert(0, {BACKEND!r})\n"
                f"os.chdir({BACKEND!r})\n"
                "import database\n"
                "database.init_db()\n"
                "print('数据库模板创建成功')\n"
            )

        try:
            run(f'"{sys.executable}" "{script}"', cwd=BACKEND)
        except subprocess.CalledProcessError as error:
            print_status(f"[错误] 创建数据库模板失败: {error}")
            print_status("  模板库是打包版首启建库的唯一来源，缺了它注册界面不会出现。")
            sys.exit(1)

        generated = os.path.join(workdir, 'inventory.db')
        if not os.path.exists(generated):
            print_status(f"[错误] 模板库未生成: {generated}")
            sys.exit(1)

        verify_db_template(generated)
        shutil.copy2(generated, template_path)
        print_status(f"[OK] 空数据库模板已创建: {template_path}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def verify_db_template(db_path):
    """模板库上线前自检：必须空账号、空账本，且结构能过上线版只读比对。"""
    import sqlite3

    con = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")}
        missing = {'users', 'accounts', 'account_moves'} - tables
        if missing:
            raise SystemExit(f"[错误] 模板库缺表: {sorted(missing)}")
        users = con.execute("select count(*) from users").fetchone()[0]
        accounts = con.execute("select count(*) from accounts").fetchone()[0]
        if users or accounts:
            raise SystemExit(
                f"[错误] 模板库不是空库（users={users}, accounts={accounts}）；"
                "打包版首启会判成「已初始化」，注册入口不会出现")
    finally:
        con.close()

    verify_script = (
        "import os, sys\n"
        f"sys.path.insert(0, {BACKEND!r})\n"
        "import database\n"
        "database._import_model_modules()\n"
        "database.verify_schema_matches_models(database._engine)\n"
        "print('模板结构比对通过')\n"
    )
    verify_path = os.path.join(os.path.dirname(db_path), 'verify_template.py')
    with open(verify_path, 'w', encoding='utf-8') as f:
        f.write(verify_script)
    env = _build_subprocess_env(
        dict(os.environ, INVENTORY_WORKSPACE=os.path.dirname(db_path)), encoding="utf-8",
    )
    env.pop('INVENTORY_TEST_MODE', None)
    env.pop('INVENTORY_TEST_RUN_ID', None)
    result = subprocess.run([sys.executable, verify_path], capture_output=True,
                            encoding='utf-8', env=env, cwd=BACKEND)
    if result.returncode != 0:
        print_status("[错误] 模板库过不了上线版结构比对，打包版首启会拒绝启动：")
        print_status((result.stdout or '') + (result.stderr or ''))
        sys.exit(1)
    print_status("[OK] 模板结构比对通过")


def run_pyinstaller():
    """运行 PyInstaller 打包"""
    print_status("\n" + "=" * 50)
    print_status("步骤 3/4: PyInstaller 打包...")
    print_status("=" * 50)

    # 检查 PyInstaller
    try:
        import PyInstaller
        print_status(f"PyInstaller 版本: {PyInstaller.__version__}")
    except ImportError:
        print_status("安装 PyInstaller...")
        run("pip install pyinstaller")

    # 清理旧构建
    for d in ['build', 'dist']:
        dpath = os.path.join(ROOT, d)
        if os.path.exists(dpath):
            shutil.rmtree(dpath, ignore_errors=True)
            print_status(f"已清理: {dpath}")

    # 运行打包
    run("pyinstaller inventory.spec", cwd=ROOT)

    # 检查输出
    exe_path = os.path.join(DIST, APP_EXE_NAME)
    if not os.path.exists(exe_path):
        print_status(f"[错误] 打包失败，exe 不存在: {exe_path}")
        sys.exit(1)
    print_status(f"[OK] 打包完成: {exe_path}")


def build_mcp_server():
    """构建 MCP 服务器独立 exe（stdio 传输，单文件）

    必须在 run_pyinstaller() 之后跑：后者会清空 build/ 与 dist/。
    """
    print_status("\n" + "=" * 50)
    print_status("步骤 3.5/5: 构建 MCP 服务器 exe...")
    print_status("=" * 50)

    run("pyinstaller --noconfirm mcp_server.spec", cwd=ROOT)

    if not os.path.exists(MCP_EXE):
        print_status(f"[错误] MCP 打包失败，exe 不存在: {MCP_EXE}")
        sys.exit(1)
    size_mb = os.path.getsize(MCP_EXE) / (1024 * 1024)
    print_status(f"[OK] MCP 服务器构建完成: {MCP_EXE} ({size_mb:.1f}MB)")


def create_installer():
    """创建安装脚本和桌面快捷方式"""
    print_status("\n" + "=" * 50)
    print_status("步骤 4/4: 创建安装脚本...")
    print_status("=" * 50)

    # 创建安装脚本
    install_bat = os.path.join(DIST, '安装.bat')
    install_content = rf'''@echo off
chcp 65001 >nul 2>&1
title 进销存管理系统 - 安装

echo ========================================
echo    进销存管理系统 - 安装程序
echo ========================================
echo.

:: 获取当前目录
set "APP_DIR=%~dp0"
set "EXE_PATH=%APP_DIR%{APP_EXE_NAME}"

:: 检查 exe 是否存在
if not exist "%EXE_PATH%" (
    echo [错误] 找不到 {APP_EXE_NAME}
    pause
    exit /b 1
)

:: 创建桌面快捷方式
echo [1/2] 创建桌面快捷方式...
powershell -NoProfile -ExecutionPolicy Bypass -File "%APP_DIR%create_shortcut.ps1"

if errorlevel 1 (
    echo [警告] 创建桌面快捷方式失败，请手动创建
) else (
    echo [OK] 桌面快捷方式已创建
)

echo.
echo [2/2] 安装完成！
echo.
echo  桌面快捷方式: 进销存管理系统
echo  数据存储位置: %APPDATA%\进销存管理系统
echo.
echo  双击桌面图标即可启动系统
echo ========================================
pause
'''
    with open(install_bat, 'w', encoding='utf-8') as f:
        f.write(install_content)
    print_status(f"[OK] 安装脚本已创建: {install_bat}")

    # 创建 PowerShell 快捷方式脚本
    ps1_path = os.path.join(DIST, 'create_shortcut.ps1')
    ps1_content = f'''$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$s = $ws.CreateShortcut("$desktop\\进销存管理系统.lnk")
$s.TargetPath = Join-Path $PSScriptRoot '{APP_EXE_NAME}'
$s.WorkingDirectory = $PSScriptRoot
$s.IconLocation = Join-Path $PSScriptRoot 'app_icon.ico'
$s.Save()
'''
    # 使用 UTF-8 BOM 编码，避免 PowerShell 中文乱码
    with open(ps1_path, 'w', encoding='utf-8-sig') as f:
        f.write(ps1_content)
    print_status(f"[OK] 快捷方式脚本已创建: {ps1_path}")

    # 创建卸载脚本
    uninstall_bat = os.path.join(DIST, '卸载.bat')
    uninstall_content = r'''@echo off
chcp 65001 >nul 2>&1
title 进销存管理系统 - 卸载

echo ========================================
echo    进销存管理系统 - 卸载
echo ========================================
echo.
echo [警告] 此操作将：
echo   1. 删除桌面快捷方式
echo   2. 删除程序文件
echo.
echo [注意] 您的业务数据保存在:
echo   %APPDATA%\进销存管理系统
echo   不会被删除，可手动清理
echo.
set /p confirm="确认卸载？(y/N): "
if /i not "%confirm%"=="y" exit /b 0

:: 删除桌面快捷方式
del "%USERPROFILE%\Desktop\进销存管理系统.lnk" 2>nul

echo [OK] 卸载完成
echo 如需删除数据，请手动删除: %APPDATA%\进销存管理系统
pause
'''
    with open(uninstall_bat, 'w', encoding='utf-8') as f:
        f.write(uninstall_content)
    print_status(f"[OK] 卸载脚本已创建: {uninstall_bat}")

    # 复制图标到 dist 目录（用于手动创建快捷方式）
    icon_src = os.path.join(ROOT, 'app_icon.ico')
    if os.path.exists(icon_src):
        shutil.copy2(icon_src, os.path.join(DIST, 'app_icon.ico'))
        print_status(f"[OK] 图标已复制到发布目录")

    # 复制 MCP 服务器 exe（AI 工具通过 mcpServers 启动，需与主程序同目录以共用实例身份）
    if os.path.exists(MCP_EXE):
        shutil.copy2(MCP_EXE, os.path.join(DIST, MCP_EXE_NAME))
        print_status(f"[OK] MCP 服务器已复制到发布目录")

    print_status(f"\n发布目录: {DIST}")
    print_status("将此目录打包成 zip 即可分发给用户")


def build_installer_exe():
    """构建一键安装器 exe（内嵌应用文件）"""
    print_status("\n" + "=" * 50)
    print_status("步骤 5/5: 构建一键安装器...")
    print_status("=" * 50)

    # dist2 是安装器内嵌的应用副本，必须每次都从本次 dist 重新复制。
    # 只在「不存在时复制」会把上一次构建的程序打进新安装包——安装包版本看着新、
    # 装出来还是旧代码，而且构建日志全绿，只在装完运行才暴露。
    src = DIST
    if not os.path.exists(src):
        print_status(f"[错误] 应用目录不存在，无法构建安装器: {src}")
        sys.exit(1)
    app_dist = os.path.join(ROOT, 'dist2', '进销存管理系统')
    if os.path.exists(app_dist):
        shutil.rmtree(app_dist, ignore_errors=True)
    os.makedirs(os.path.join(ROOT, 'dist2'), exist_ok=True)
    shutil.copytree(src, app_dist)
    print_status(f"[OK] 已复制应用文件到 {app_dist}")

    run("pyinstaller --noconfirm installer.spec", cwd=ROOT)

    installer_exe = os.path.join(ROOT, 'dist', '进销存管理系统安装包.exe')
    if os.path.exists(installer_exe):
        size_mb = os.path.getsize(installer_exe) / (1024 * 1024)
        print_status(f"[OK] 安装器构建完成: {installer_exe} ({size_mb:.1f}MB)")
    else:
        print_status("[错误] 安装器构建失败")
        sys.exit(1)


def write_build_version(build_number=None):
    """把版本信息写进 backend/build_version.py（界面与 /api/health 的唯一来源）

    必须在打包之前跑：版本号是构建产物的一部分，事后补写不会进已打好的 exe。
    构建号默认取当前 HEAD 的提交数，保证每次构建的版本号唯一。
    """
    print_status("\n" + "=" * 50)
    print_status("步骤 0/5: 写入构建版本号...")
    print_status("=" * 50)

    script = os.path.join(ROOT, 'scripts', 'write_build_version.py')
    cmd = f'"{sys.executable}" "{script}"'
    if build_number:
        cmd += f' --build {build_number}'
    run(cmd, cwd=ROOT)


def _validate_portable_host(runtime_dir):
    if sys.platform != 'win32' or platform.machine().lower() not in ('amd64', 'x86_64') or sys.maxsize <= 2**32:
        raise RuntimeError("请在 Windows x64 上用 64 位 Python 构建单文件版。")
    runtime = check_runtime(Path(runtime_dir))
    import webview
    if 'WEBVIEW2_RUNTIME_PATH' not in webview.settings:
        raise RuntimeError("单文件构建需要支持 WEBVIEW2_RUNTIME_PATH 的 pywebview（6.1 或以上）。")
    return runtime


def _portable_pyinstaller(spec, directory, stage, env=None):
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm",
         "--distpath", str(directory), "--workpath", str(stage), spec],
        cwd=ROOT, check=True, env=_build_subprocess_env(env),
    )


def _assert_portable_contents(exe, mcp_digest):
    import hashlib
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    entries = {name.replace('\\', '/'): name for name in archive.toc}
    mcp_entry = f'portable/{MCP_EXE_NAME}'
    required = {
        f'portable/{MANIFEST}', mcp_entry, f'portable/webview2/{RUNTIME_EXE}',
        'portable/webview2/msedge.dll', 'portable/webview2/icudtl.dat',
        'frontend/dist/index.html', 'backend/inventory.db.template',
    }
    missing = required - entries.keys()
    if missing or not any(name.startswith('portable/webview2/locales/') for name in entries):
        raise RuntimeError(f"单文件归档缺少工作所需的资源：{sorted(missing) or ['WebView2 本地化资源']}")
    if any(Path(name).suffix.lower() in {'.db', '.sqlite', '.sqlite3'} for name in entries):
        raise RuntimeError("单文件归档含账本文件，拒绝交付。")
    if hashlib.sha256(archive.extract(entries[mcp_entry])).hexdigest() != mcp_digest:
        raise RuntimeError("单文件归档内的 MCP 校验失败，拒绝交付。")


def build_portable(runtime_dir, build_number=None):
    """单独构建一个免安装的 exe；常规 dist 与安装器流程不变。"""
    runtime = _validate_portable_host(runtime_dir)
    write_build_version(build_number)
    build_frontend()
    create_db_template()

    PORTABLE_DIST.mkdir(parents=True, exist_ok=True)
    # 用同盘临时目录验证新产物，成功后原子替换目标，不覆盖常规安装包。
    with tempfile.TemporaryDirectory(prefix='.portable-build-', dir=PORTABLE_DIST) as temp:
        temp_root = Path(temp)
        mcp_output = temp_root / 'mcp'
        _portable_pyinstaller("mcp_server.spec", mcp_output, temp_root / 'mcp-work')
        mcp_exe = mcp_output / MCP_EXE_NAME
        require_x64_exe(mcp_exe)
        digest = sha256_file(mcp_exe)
        manifest = temp_root / MANIFEST
        manifest.write_text(json.dumps({"mcp_sha256": digest}), encoding='utf-8')
        env = dict(os.environ, INVENTORY_PORTABLE_RUNTIME_DIR=str(runtime),
                   INVENTORY_PORTABLE_MCP_EXE=str(mcp_exe),
                   INVENTORY_PORTABLE_MANIFEST=str(manifest))
        destination = temp_root / 'app'
        _portable_pyinstaller("inventory.spec", destination, temp_root / 'app-work', env=env)
        staged = destination / APP_EXE_NAME
        require_x64_exe(staged)
        if {entry.name for entry in destination.iterdir()} != {APP_EXE_NAME}:
            raise RuntimeError("单文件构建产出了旁置文件，拒绝交付。")
        _assert_portable_contents(staged, digest)
        output = PORTABLE_DIST / APP_EXE_NAME
        os.replace(staged, output)
    print_status(f"[OK] 单文件 Windows 版: {output}")


def main(build_number=None):
    print_status("=" * 50)
    print_status("  进销存管理系统 - 一键构建")
    print_status("=" * 50)

    # 版本号先写：它要进前端 dist 与后端产物
    write_build_version(build_number)

    # 检查前端 dist 是否已存在
    frontend_dist = os.path.join(FRONTEND, 'dist')
    if not os.path.exists(frontend_dist):
        build_frontend()
    else:
        print_status("[跳过] 前端 dist 已存在，如需重新构建请先删除 frontend/dist")

    create_db_template()
    run_pyinstaller()
    build_mcp_server()
    create_installer()
    build_installer_exe()

    print_status("\n" + "=" * 50)
    print_status("  构建全部完成！")
    print_status("=" * 50)
    print_status(f"  安装包: dist/进销存管理系统安装包.exe")
    print_status(f"  应用目录: {DIST}")
    print_status("=" * 50)


if __name__ == '__main__':
    import argparse

    configure_cli_output()
    parser = argparse.ArgumentParser(description="构建进销存管理系统发布物")
    parser.add_argument('--build', default=None,
                        help='构建号，通常填发布票号（如 403）；缺省用提交数')
    parser.add_argument('--portable', type=Path, metavar='WEBVIEW2_X64_DIR',
                        help='构建单文件 Windows 版，传入已解压的微软 WebView2 x64 固定版目录')
    options = parser.parse_args()
    if options.portable is None:
        main(options.build)
    else:
        build_portable(options.portable, options.build)

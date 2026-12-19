"""进销存管理系统 - 一键构建脚本

功能：
1. 构建前端 (npm run build)
2. 创建数据库模板
3. 运行 PyInstaller 打包
4. 创建安装脚本（含桌面快捷方式）

使用方法：
    python build.py
"""

import os
import sys
import subprocess
import shutil
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.join(ROOT, 'frontend')
BACKEND = os.path.join(ROOT, 'backend')
DIST = os.path.join(ROOT, 'dist', '进销存管理系统')

# MCP 服务器独立 exe（stdio 传输，AI 工具通过 mcpServers 启动）
MCP_EXE_NAME = 'inventory-mcp.exe'
MCP_EXE = os.path.join(ROOT, 'dist', MCP_EXE_NAME)


def run(cmd, cwd=None, check=True):
    """执行命令并实时输出"""
    print(f"\n>>> {cmd}")
    result = subprocess.run(
        cmd, shell=True, cwd=cwd, check=check,
        stdout=sys.stdout, stderr=sys.stderr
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
        print(f"[OK] 已把 {changed} 个前端产物的换行规范为 LF")


def build_frontend():
    """构建前端"""
    print("\n" + "=" * 50)
    print("步骤 1/4: 构建前端...")
    print("=" * 50)

    # 检查 node_modules
    if not os.path.exists(os.path.join(FRONTEND, 'node_modules')):
        print("安装前端依赖...")
        run("npm install", cwd=FRONTEND)

    # 构建
    run("npm run build", cwd=FRONTEND)

    dist_dir = os.path.join(FRONTEND, 'dist')
    if not os.path.exists(dist_dir):
        print(f"[错误] 前端构建失败，{dist_dir} 不存在")
        sys.exit(1)
    normalize_dist_line_endings()
    print("[OK] 前端构建完成")


def create_db_template():
    """创建空数据库模板（首次安装时使用）

    模板必须是**空库**：打包版首启把它复制成工作区库，再由网页建首个管理员。
    从开发库 backend/inventory.db 复制会把开发环境的账号与账本一起发出去，
    用户首启即被判成「已初始化」，注册入口直接关闭（#403）。
    所以模板一律在临时工作区里跑 init_db() 现造，不读、不改开发库。
    """
    print("\n" + "=" * 50)
    print("步骤 2/4: 创建数据库模板...")
    print("=" * 50)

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
            print(f"[错误] 创建数据库模板失败: {error}")
            print("  模板库是打包版首启建库的唯一来源，缺了它注册界面不会出现。")
            sys.exit(1)

        generated = os.path.join(workdir, 'inventory.db')
        if not os.path.exists(generated):
            print(f"[错误] 模板库未生成: {generated}")
            sys.exit(1)

        verify_db_template(generated)
        shutil.copy2(generated, template_path)
        print(f"[OK] 空数据库模板已创建: {template_path}")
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
    env = dict(os.environ, INVENTORY_WORKSPACE=os.path.dirname(db_path))
    env.pop('INVENTORY_TEST_MODE', None)
    env.pop('INVENTORY_TEST_RUN_ID', None)
    result = subprocess.run([sys.executable, verify_path], capture_output=True,
                            text=True, env=env, cwd=BACKEND)
    if result.returncode != 0:
        print("[错误] 模板库过不了上线版结构比对，打包版首启会拒绝启动：")
        print((result.stdout or '') + (result.stderr or ''))
        sys.exit(1)
    print("[OK] 模板结构比对通过")


def run_pyinstaller():
    """运行 PyInstaller 打包"""
    print("\n" + "=" * 50)
    print("步骤 3/4: PyInstaller 打包...")
    print("=" * 50)

    # 检查 PyInstaller
    try:
        import PyInstaller
        print(f"PyInstaller 版本: {PyInstaller.__version__}")
    except ImportError:
        print("安装 PyInstaller...")
        run("pip install pyinstaller")

    # 清理旧构建
    for d in ['build', 'dist']:
        dpath = os.path.join(ROOT, d)
        if os.path.exists(dpath):
            shutil.rmtree(dpath, ignore_errors=True)
            print(f"已清理: {dpath}")

    # 运行打包
    run("pyinstaller inventory.spec", cwd=ROOT)

    # 检查输出
    exe_path = os.path.join(DIST, '进销存管理系统.exe')
    if not os.path.exists(exe_path):
        print(f"[错误] 打包失败，exe 不存在: {exe_path}")
        sys.exit(1)
    print(f"[OK] 打包完成: {exe_path}")


def build_mcp_server():
    """构建 MCP 服务器独立 exe（stdio 传输，单文件）

    必须在 run_pyinstaller() 之后跑：后者会清空 build/ 与 dist/。
    """
    print("\n" + "=" * 50)
    print("步骤 3.5/5: 构建 MCP 服务器 exe...")
    print("=" * 50)

    run("pyinstaller --noconfirm mcp_server.spec", cwd=ROOT)

    if not os.path.exists(MCP_EXE):
        print(f"[错误] MCP 打包失败，exe 不存在: {MCP_EXE}")
        sys.exit(1)
    size_mb = os.path.getsize(MCP_EXE) / (1024 * 1024)
    print(f"[OK] MCP 服务器构建完成: {MCP_EXE} ({size_mb:.1f}MB)")


def create_installer():
    """创建安装脚本和桌面快捷方式"""
    print("\n" + "=" * 50)
    print("步骤 4/4: 创建安装脚本...")
    print("=" * 50)

    # 创建安装脚本
    install_bat = os.path.join(DIST, '安装.bat')
    install_content = r'''@echo off
chcp 65001 >nul 2>&1
title 进销存管理系统 - 安装

echo ========================================
echo    进销存管理系统 - 安装程序
echo ========================================
echo.

:: 获取当前目录
set "APP_DIR=%~dp0"
set "EXE_PATH=%APP_DIR%进销存管理系统.exe"

:: 检查 exe 是否存在
if not exist "%EXE_PATH%" (
    echo [错误] 找不到 进销存管理系统.exe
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
    print(f"[OK] 安装脚本已创建: {install_bat}")

    # 创建 PowerShell 快捷方式脚本
    ps1_path = os.path.join(DIST, 'create_shortcut.ps1')
    ps1_content = '''$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$s = $ws.CreateShortcut("$desktop\\进销存管理系统.lnk")
$s.TargetPath = Join-Path $PSScriptRoot '进销存管理系统.exe'
$s.WorkingDirectory = $PSScriptRoot
$s.IconLocation = Join-Path $PSScriptRoot 'app_icon.ico'
$s.Save()
'''
    # 使用 UTF-8 BOM 编码，避免 PowerShell 中文乱码
    with open(ps1_path, 'w', encoding='utf-8-sig') as f:
        f.write(ps1_content)
    print(f"[OK] 快捷方式脚本已创建: {ps1_path}")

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
    print(f"[OK] 卸载脚本已创建: {uninstall_bat}")

    # 复制图标到 dist 目录（用于手动创建快捷方式）
    icon_src = os.path.join(ROOT, 'app_icon.ico')
    if os.path.exists(icon_src):
        shutil.copy2(icon_src, os.path.join(DIST, 'app_icon.ico'))
        print(f"[OK] 图标已复制到发布目录")

    # 复制 MCP 服务器 exe（AI 工具通过 mcpServers 启动，需与主程序同目录以共用实例身份）
    if os.path.exists(MCP_EXE):
        shutil.copy2(MCP_EXE, os.path.join(DIST, MCP_EXE_NAME))
        print(f"[OK] MCP 服务器已复制到发布目录")

    print(f"\n发布目录: {DIST}")
    print("将此目录打包成 zip 即可分发给用户")


def build_installer_exe():
    """构建一键安装器 exe（内嵌应用文件）"""
    print("\n" + "=" * 50)
    print("步骤 5/5: 构建一键安装器...")
    print("=" * 50)

    # dist2 是安装器内嵌的应用副本，必须每次都从本次 dist 重新复制。
    # 只在「不存在时复制」会把上一次构建的程序打进新安装包——安装包版本看着新、
    # 装出来还是旧代码，而且构建日志全绿，只在装完运行才暴露。
    src = DIST
    if not os.path.exists(src):
        print(f"[错误] 应用目录不存在，无法构建安装器: {src}")
        sys.exit(1)
    app_dist = os.path.join(ROOT, 'dist2', '进销存管理系统')
    if os.path.exists(app_dist):
        shutil.rmtree(app_dist, ignore_errors=True)
    os.makedirs(os.path.join(ROOT, 'dist2'), exist_ok=True)
    shutil.copytree(src, app_dist)
    print(f"[OK] 已复制应用文件到 {app_dist}")

    run("pyinstaller --noconfirm installer.spec", cwd=ROOT)

    installer_exe = os.path.join(ROOT, 'dist', '进销存管理系统安装包.exe')
    if os.path.exists(installer_exe):
        size_mb = os.path.getsize(installer_exe) / (1024 * 1024)
        print(f"[OK] 安装器构建完成: {installer_exe} ({size_mb:.1f}MB)")
    else:
        print("[错误] 安装器构建失败")
        sys.exit(1)


def write_build_version(build_number=None):
    """把版本信息写进 backend/build_version.py（界面与 /api/health 的唯一来源）

    必须在打包之前跑：版本号是构建产物的一部分，事后补写不会进已打好的 exe。
    构建号默认取当前 HEAD 的提交数，保证每次构建的版本号唯一。
    """
    print("\n" + "=" * 50)
    print("步骤 0/5: 写入构建版本号...")
    print("=" * 50)

    script = os.path.join(ROOT, 'scripts', 'write_build_version.py')
    cmd = f'"{sys.executable}" "{script}"'
    if build_number:
        cmd += f' --build {build_number}'
    run(cmd, cwd=ROOT)


def main(build_number=None):
    print("=" * 50)
    print("  进销存管理系统 - 一键构建")
    print("=" * 50)

    # 版本号先写：它要进前端 dist 与后端产物
    write_build_version(build_number)

    # 检查前端 dist 是否已存在
    frontend_dist = os.path.join(FRONTEND, 'dist')
    if not os.path.exists(frontend_dist):
        build_frontend()
    else:
        print("[跳过] 前端 dist 已存在，如需重新构建请先删除 frontend/dist")

    create_db_template()
    run_pyinstaller()
    build_mcp_server()
    create_installer()
    build_installer_exe()

    print("\n" + "=" * 50)
    print("  构建全部完成！")
    print("=" * 50)
    print(f"  安装包: dist/进销存管理系统安装包.exe")
    print(f"  应用目录: {DIST}")
    print("=" * 50)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description="构建进销存管理系统发布物")
    parser.add_argument('--build', default=None,
                        help='构建号，通常填发布票号（如 403）；缺省用提交数')
    options = parser.parse_args()
    main(options.build)
# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 - 进销存 MCP 服务器（stdio 独立可执行文件）

构建命令: pyinstaller --noconfirm mcp_server.spec
输出: dist/inventory-mcp.exe（单文件，console=True，stdio 直通不重定向）

与 inventory.spec 分开的原因：MCP 走 stdio 传输，launcher.py 会把 stdout/stderr
指向 os.devnull，复用它会把协议通道毁掉；主程序也保持 console=False 不变。
"""

import os
from PyInstaller.utils.hooks import collect_submodules, copy_metadata

block_cipher = None

# 项目根目录
ROOT = os.path.abspath('.')

# 后端代码目录
BACKEND = os.path.join(ROOT, 'backend')

# 收集隐式依赖：mcp 本体 + 它的传递依赖，以及 backend 侧的运行时依赖
hidden_imports = [
    # MCP 协议栈
    'mcp.server',
    'mcp.server.models',
    'mcp.server.stdio',
    'mcp.types',
    'mcp.shared.message',
    'mcp.shared.session',
    # mcp 的传递依赖
    'anyio',
    'anyio.lowlevel',
    'anyio.streams.memory',
    'httpx',
    'httpx_sse',
    'jsonschema',
    'pydantic',
    'pydantic_settings',
    'jwt',
    'sse_starlette',
    'starlette',
    'uvicorn',
    # backend 侧隐式依赖
    'sqlalchemy.dialects.sqlite',
    'sqlalchemy.sql.default_comparator',
    'yaml',
    'openpyxl',
    'multipart',
    'pywintypes',
    'win32api',
    'win32con',
]

# policy/__init__.py 用 importlib.import_module(f"policy.{submodule}") 惰性导出，
# 静态分析扫不到这些子模块。
hidden_imports += collect_submodules('policy')

# mcp/server/fastmcp/__init__.py 调 importlib.metadata.version("mcp")，需要包元数据。
datas = [
    (os.path.join(BACKEND, 'data', 'knowledge_rules'), 'backend/data/knowledge_rules'),
]
datas += copy_metadata('mcp')

# 上线产物不带迁移：MCP 独立进程只做 schema 只读比对（database.init_db 的 frozen 分支）。
MIGRATIONS_DIR = os.path.join(BACKEND, 'migrations')
migration_modules = ['migrations'] + [
    f'migrations.{name[:-3]}'
    for name in sorted(os.listdir(MIGRATIONS_DIR))
    if name.endswith('.py')
]

a = Analysis(
    [os.path.join(ROOT, 'mcp_server', 'frozen_entry.py')],
    pathex=[BACKEND, ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter', 'matplotlib', 'numpy', 'pandas', 'scipy',
        'PIL', 'pytest', 'IPython', 'jupyter',
        *migration_modules,
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='inventory-mcp',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, 'app_icon.ico'),
)

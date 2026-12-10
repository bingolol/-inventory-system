# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 - 进销存管理系统

构建命令: pyinstaller inventory.spec
输出目录: dist/进销存管理系统/
"""

import os
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

block_cipher = None

# 项目根目录
ROOT = os.path.abspath('.')

# 后端代码目录
BACKEND = os.path.join(ROOT, 'backend')

# 前端构建产物目录
FRONTEND_DIST = os.path.join(ROOT, 'frontend', 'dist')

# 收集所有隐式依赖
hidden_imports = [
    'uvicorn.logging',
    'uvicorn.loops',
    'uvicorn.loops.auto',
    'uvicorn.protocols',
    'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto',
    'uvicorn.protocols.websockets',
    'uvicorn.protocols.websockets.auto',
    'uvicorn.lifespan',
    'uvicorn.lifespan.on',
    'sqlalchemy.dialects.sqlite',
    'sqlalchemy.sql.default_comparator',
    'pydantic',
    'pydantic.deprecated.decorator',
    'openpyxl',
    'multipart',
    'webview',
    'webview.platforms.winforms',
    'webview.platforms.edgechromium',
    'webview.platforms.mshtml',
    'webview.dom',
]

# 收集 backend 下所有子模块
for mod in collect_submodules('sqlalchemy'):
    if 'sqlite' in mod or 'dialects' in mod:
        hidden_imports.append(mod)

# 上线产物剥离迁移：结构变更能力只留在开发环境（#395）。
# 名单按目录内容派生，新增迁移模块不会漏出排除名单。
MIGRATIONS_DIR = os.path.join(BACKEND, 'migrations')
migration_modules = ['migrations'] + [
    f'migrations.{name[:-3]}'
    for name in sorted(os.listdir(MIGRATIONS_DIR))
    if name.endswith('.py')
]

# backend 包目录整棵收进产物：手工列举子目录会漏（middleware / services / utils /
# policy / lineage / knowledge 都曾被漏掉，打包版 import 直接 ModuleNotFoundError）。
# 按目录内容派生，新增子包不会漏出；迁移目录按 #395 明确剔除，脚本与缓存不收。
_BACKEND_EXCLUDED_DIRS = {'migrations', '__pycache__', 'scripts', 'data'}
backend_data = [
    (os.path.join(BACKEND, '*.py'), 'backend'),
    (os.path.join(BACKEND, 'inventory.db.template'), 'backend'),
]
for _name in sorted(os.listdir(BACKEND)):
    _path = os.path.join(BACKEND, _name)
    if not os.path.isdir(_path) or _name in _BACKEND_EXCLUDED_DIRS:
        continue
    backend_data.append((_path, f'backend/{_name}'))

a = Analysis(
    [os.path.join(ROOT, 'launcher.py')],
    pathex=[BACKEND],
    binaries=[],
    datas=[
        # 后端 Python 代码（作为数据文件收集，运行时从 _MEIPASS 加载）
        *backend_data,
        # 前端构建产物
        (FRONTEND_DIST, 'frontend/dist'),
    ],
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

# exe 文件属性里的版本号：不打开程序、右键「详细信息」也能看到是哪个构建。
# 数值取自构建时写入的 backend/build_version.py，与界面和 /api/health 同源。
_version_ns = {}
exec(open(os.path.join(BACKEND, 'build_version.py'), encoding='utf-8').read(), _version_ns)
_ver = _version_ns['BUILD_INFO']
_version_tuple = (
    int(_ver['major']), int(_ver['build']),
    int(_ver['date'][:4]), 0,
)
version_info = {
    'CompanyName': '进销存管理系统',
    'FileDescription': '进销存管理系统',
    'FileVersion': f"{_ver['major']}.{_ver['build']}.{_ver['date']}.0",
    'InternalName': '进销存管理系统',
    'OriginalFilename': '进销存管理系统.exe',
    'ProductName': '进销存管理系统',
    'ProductVersion': f"{_ver['major']}.{_ver['build']}.0+{_ver['date']}.{_ver['commit']}",
    'Comments': f"提交 {_ver['commit']} · 构建于 {_ver['built_at']}",
}

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='进销存管理系统',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=os.path.join(ROOT, 'app_icon.ico'),
    version=version_info,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='进销存管理系统',
)
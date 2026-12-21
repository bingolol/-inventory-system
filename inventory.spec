# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 - 进销存管理系统

构建命令: pyinstaller inventory.spec
输出目录: dist/进销存管理系统/
"""

import os
import stat
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

# 项目根目录
ROOT = os.path.abspath('.')
APP_EXE_BASENAME = '进销存'
portable_runtime = os.environ.get('INVENTORY_PORTABLE_RUNTIME_DIR')
portable_mcp = os.environ.get('INVENTORY_PORTABLE_MCP_EXE')
portable_manifest = os.environ.get('INVENTORY_PORTABLE_MANIFEST')
portable = bool(portable_runtime or portable_mcp or portable_manifest)
if portable and not (portable_runtime and portable_mcp and portable_manifest):
    raise RuntimeError('单文件资源配置不完整，请使用 build.py --portable。')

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
    (os.path.join(BACKEND, 'data', 'knowledge_rules'), 'backend/data/knowledge_rules'),
]
frontend_data = [(FRONTEND_DIST, 'frontend/dist')]
if portable:
    # 便携产物只收可执行代码和公开静态资源。即使构建目录里残留账本、
    # 备份或日志，也不能因复制整棵目录而把数据带进一个可转发的 exe。
    def portable_files(root, target, extensions, excluded=()):
        for directory, dirs, files in os.walk(root):
            base = Path(directory)
            dirs[:] = sorted(name for name in dirs if name not in excluded
                             and not is_link(base / name))
            for name in sorted(files):
                item = base / name
                if item.suffix.lower() in extensions and not is_link(item):
                    yield (str(item), (Path(target) / base.relative_to(root)).as_posix())

    def is_link(item):
        info = item.lstat()
        return item.is_symlink() or bool(
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    backend_path = Path(BACKEND)
    template = backend_path / 'inventory.db.template'
    if not template.is_file() or is_link(template):
        raise RuntimeError('单文件构建需要 build.py 生成的空账本模板。')
    rule_path = backend_path / 'data' / 'knowledge_rules'
    backend_data = [*portable_files(backend_path, 'backend', {'.py'}, _BACKEND_EXCLUDED_DIRS),
                    (str(template), 'backend'),
                    *portable_files(rule_path, 'backend/data/knowledge_rules', {'.yaml'})]
    frontend_data = list(portable_files(Path(FRONTEND_DIST), 'frontend/dist',
                        {'.html', '.js', '.css', '.svg', '.ico', '.png', '.jpg', '.jpeg',
                         '.webp', '.avif', '.woff', '.woff2'}))
else:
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
        *frontend_data,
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
    noarchive=False,
)

pyz = PYZ(a.pure)

# exe 文件属性里的版本号：不打开程序、右键「详细信息」也能看到是哪个构建。
# 数值取自构建时写入的 backend/build_version.py，与界面和 /api/health 同源。
# PyInstaller 6.x 的 version 参数只接受版本资源文件路径，不接受 dict，
# 所以这里按它的格式写一个临时 .txt 再传进去。
_version_ns = {}
exec(Path(BACKEND, 'build_version.py').read_text(encoding='utf-8'), _version_ns)
_ver = _version_ns['BUILD_INFO']

# 数值四段必须是整数：主版本、构建号、年份、0
_num = (int(_ver['major']), int(_ver['build']), int(_ver['date'][:4]), 0)
_version_tuple = "(" + ", ".join(str(n) for n in _num) + ")"
_version_text = f"{_ver['major']}.{_ver['build']}.0+{_ver['date']}.{_ver['commit']}"
_version_resource = os.path.join(ROOT, 'build', 'version_info.txt')
os.makedirs(os.path.dirname(_version_resource), exist_ok=True)
with open(_version_resource, 'w', encoding='utf-8') as _f:
    _f.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={_version_tuple},
    prodvers={_version_tuple},
    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)
  ),
  kids=[
    StringFileInfo([StringTable('080404B0', [
      StringStruct('CompanyName', '进销存管理系统'),
      StringStruct('FileDescription', '进销存管理系统'),
      StringStruct('FileVersion', '{_version_text}'),
      StringStruct('InternalName', '进销存管理系统'),
      StringStruct('OriginalFilename', '{APP_EXE_BASENAME}.exe'),
      StringStruct('ProductName', '进销存管理系统'),
      StringStruct('ProductVersion', '{_version_text}'),
      StringStruct('Comments', '提交 {_ver['commit']} · 构建于 {_ver['built_at']}'),
    ])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
""")

portable_payload = (
    [
        a.binaries, a.datas,
        # DATA 原样打入 Microsoft 签名的运行时与 MCP，不扫描或重写内部 exe/dll。
        Tree(portable_runtime, prefix='portable/webview2', typecode='DATA'),
        [('portable/inventory-mcp.exe', portable_mcp, 'DATA'),
         ('portable/manifest.json', portable_manifest, 'DATA')],
    ] if portable else []
)

exe = EXE(
    pyz,
    a.scripts,
    *portable_payload,
    [],
    exclude_binaries=not portable,
    name=APP_EXE_BASENAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=not portable,
    console=False,
    icon=os.path.join(ROOT, 'app_icon.ico'),
    version=_version_resource,
)

if not portable:
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name='进销存管理系统',
    )
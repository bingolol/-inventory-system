"""工作区目录配置模块

提供所有数据文件路径的单一来源（AP-8），支持两种运行模式：
1. 开发模式：基于项目源码目录（向后兼容）
2. 打包模式（PyInstaller）：基于用户工作区目录（%APPDATA%/进销存管理系统）

路径优先级：
1. 环境变量 INVENTORY_WORKSPACE（最高优先级，用于自定义部署）
2. 打包模式：sys._MEIPASS 存在时 → %APPDATA%/进销存管理系统
3. 开发模式：项目根目录（向后兼容，不影响现有开发流程）
"""
if __package__:
    from .workspace_paths import workspace_db_path
else:
    from workspace_paths import workspace_db_path

import os
import sys
import logging
import json
from pathlib import Path

logger = logging.getLogger("inventory")


def is_frozen() -> bool:
    """判断是否在 PyInstaller 打包环境中运行"""
    return getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS')


def get_workspace_root() -> str:
    """获取工作区根目录

    打包模式：C:\\Users\\<用户>\\AppData\\Roaming\\进销存管理系统
    开发模式：<项目根目录>/backend（向后兼容原有数据位置）
    """
    # 1. 环境变量覆盖
    env_ws = os.environ.get('INVENTORY_WORKSPACE')
    if os.environ.get('INVENTORY_TEST_MODE') == '1' or os.environ.get('INVENTORY_TEST_RUN_ID'):
        _validate_test_workspace(env_ws)
    if env_ws:
        return env_ws

    if is_frozen():
        # 打包模式：使用 %APPDATA%
        app_data = os.environ.get('APPDATA', os.path.expanduser('~'))
        return os.path.join(app_data, '进销存管理系统')

    # 开发模式：backend/ 目录（向后兼容，数据文件原来就在 backend/ 下）
    return os.path.dirname(os.path.abspath(__file__))


def _validate_test_workspace(root):
    """测试进程必须同时具备显式工作区、运行标识和匹配的所有权标记。"""
    run_id = os.environ.get('INVENTORY_TEST_RUN_ID')
    if os.environ.get('INVENTORY_TEST_MODE') != '1' or not root or not run_id:
        raise RuntimeError('测试工作区配置不完整，拒绝加载业务数据库。')
    try:
        location = Path(root).resolve()
        marker = json.loads((location / '.inventory-test-workspace.json').read_text(encoding='utf-8'))
        valid = marker == {'run_id': run_id, 'root': str(location)}
    except (OSError, ValueError, TypeError):
        valid = False
    if not valid:
        raise RuntimeError('测试工作区标记缺失或不匹配，拒绝加载业务数据库。')


def get_test_run_id():
    """仅在已核验的测试模式下返回本次运行标识。"""
    if os.environ.get('INVENTORY_TEST_MODE') == '1':
        _validate_test_workspace(os.environ.get('INVENTORY_WORKSPACE'))
        return os.environ['INVENTORY_TEST_RUN_ID']
    return None


def get_internal_dir() -> str:
    """获取打包内部资源目录（PyInstaller 的 _MEIPASS）

    开发模式下返回项目根目录（frontend/dist 在项目根目录下）
    """
    if is_frozen():
        return sys._MEIPASS
    # 开发模式：返回项目根目录（frontend/dist 的父目录）
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))




def get_db_path() -> str:
    """数据库文件路径"""
    return workspace_db_path(get_workspace_root())


def get_uploads_dir() -> str:
    """图片上传目录"""
    return os.path.join(get_workspace_root(), 'uploads', 'images')


def get_uploads_root() -> str:
    """uploads 根目录（用于静态文件挂载）"""
    return os.path.join(get_workspace_root(), 'uploads')


def get_pdfs_dir() -> str:
    """PDF 存储目录"""
    return os.path.join(get_workspace_root(), 'pdfs')


def get_backup_dir() -> str:
    """热备份目录

    开发模式：项目根目录/hot_backup（向后兼容）
    打包模式：工作区根目录/hot_backup
    """
    if os.environ.get('INVENTORY_WORKSPACE') or is_frozen():
        return os.path.join(get_workspace_root(), 'hot_backup')
    # 开发模式：项目根目录/hot_backup
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'hot_backup')


def get_log_path() -> str:
    """日志文件路径"""
    return os.path.join(get_workspace_root(), 'app.log')


def get_port_path() -> str:
    """运行端口记录文件路径（打包模式下供浏览器/外部工具读取实际端口）"""
    return os.path.join(get_workspace_root(), 'port.txt')


def get_startup_error_path() -> str:
    """启动硬约束失败原因文件路径

    后端跑在 launcher 的后台线程里，线程内 sys.exit 只会让端口起不来，主线程只能
    报「启动超时」。硬约束失败时把真实原因写在这里，launcher 超时后引用它。
    """
    return os.path.join(get_workspace_root(), 'startup_error.txt')


def get_frontend_dist_dir() -> str:
    """前端 dist 目录

    打包模式：内嵌在 _MEIPASS/frontend_dist 中
    开发模式：项目根目录/frontend/dist
    """
    return os.path.join(get_internal_dir(), 'frontend', 'dist')


def get_db_template_path() -> str:
    """空库模板路径（打包版首启建库的唯一来源）

    模板与 backend 包一起收集，位置是 <内部资源>/backend/inventory.db.template；
    开发模式下即 backend/inventory.db.template。路径只在这里定义一份，
    构建脚本与运行时都从这里取，避免两处各写一条路径。
    """
    return os.path.join(get_internal_dir(), 'backend', 'inventory.db.template')


def ensure_workspace():
    """首次运行时自动创建工作区目录结构"""
    dirs = [
        get_workspace_root(),
        get_uploads_dir(),
        get_pdfs_dir(),
        get_backup_dir(),
    ]
    for d in dirs:
        if not os.path.exists(d):
            os.makedirs(d, exist_ok=True)
            logger.info(f"工作区目录已创建: {d}")

    # 如果工作区中没有数据库，从内置模板复制（首次安装）
    db_path = get_db_path()
    if is_frozen() and not os.path.exists(db_path):
        # 打包模式下，内置一个空数据库模板（构建时由 build.create_db_template 生成）。
        # 模板随 backend 包一起收集，所以位置在 <内部资源>/backend/ 下；
        # 与 spec 的 datas 声明同源，两处对不上时首启就没有库可建（#403）。
        template_db = get_db_template_path()
        if os.path.exists(template_db):
            import shutil
            from uuid import uuid4
            from workspace_seal import (
                finalize_offline_activation, prepare_offline_activation, seal_offline_copy,
            )

            root = Path(get_workspace_root()).resolve()
            stage = root / (".first-install-" + uuid4().hex + ".sqlite3")
            # 文件不存在且来自安装包空模板，才是首启。已有库从不在启动中补封印。
            plan = prepare_offline_activation(
                root, expected_current_epoch=None, source_epoch=None, initialize=True)
            shutil.copy2(template_db, stage)
            seal_offline_copy(root, stage, plan)
            os.replace(stage, db_path)
            finalize_offline_activation(root, plan)
            logger.info(f"数据库已从模板创建: {db_path}")
        else:
            # 没有模板不能静默跳过：后面的结构比对会在空库上报缺表，
            # 用户只看到「启动超时」。这里直接点名缺哪个文件。
            raise RuntimeError(f"首启缺少空库模板，无法建库：{template_db}")


# 启动时打印工作区信息（便于排障）
if is_frozen():
    logger.info(f"打包模式 - 工作区: {get_workspace_root()}")
    logger.info(f"打包模式 - 内部资源: {get_internal_dir()}")
else:
    logger.info(f"开发模式 - 工作区: {get_workspace_root()}")

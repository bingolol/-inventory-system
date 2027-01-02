"""Workspace database path shared by runtime and offline seal validation."""
import os


def workspace_db_path(root) -> str:
    """已选择的工作区内唯一业务库路径。离线副本验证亦复用此名称。"""
    return os.path.join(root, 'inventory.db')

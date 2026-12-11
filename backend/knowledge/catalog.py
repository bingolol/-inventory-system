"""#36 YAML 规则目录入口。"""
import sys
from pathlib import Path

from knowledge.spec import Catalog, load_catalog


def _default_catalog_dir() -> Path:
    """知识规则 YAML 所在目录。

    开发态按源码树解析；打包态 backend 被收进 PyInstaller 归档，__file__ 只剩归档内
    的路径，目录本身由 mcp_server.spec 的 datas 落在 _MEIPASS/backend/data 下。
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "backend" / "data" / "knowledge_rules"
    return Path(__file__).resolve().parents[1] / 'data' / 'knowledge_rules'


DEFAULT_CATALOG_DIR = _default_catalog_dir()


def load_default_catalog() -> Catalog:
    """加载 backend/data/knowledge_rules/*.yaml 并校验。"""
    return load_catalog(DEFAULT_CATALOG_DIR)

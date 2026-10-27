"""#36 YAML 规则目录入口。"""
from pathlib import Path

from knowledge.spec import Catalog, load_catalog

DEFAULT_CATALOG_DIR = Path(__file__).resolve().parents[1] / 'data' / 'knowledge_rules'


def load_default_catalog() -> Catalog:
    """加载 backend/data/knowledge_rules/*.yaml 并校验。"""
    return load_catalog(DEFAULT_CATALOG_DIR)

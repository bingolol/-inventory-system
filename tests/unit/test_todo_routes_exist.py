"""待办 route 必须是前端真实存在的页面路径（防止再次出现死链）。"""
import re
from pathlib import Path

from services.business_todos import ROUTE_PATHS

ROOT = Path(__file__).resolve().parents[2]
MENU = ROOT / 'frontend' / 'src' / 'composables' / 'menuConfig.js'


def _menu_paths() -> set[str]:
    text = MENU.read_text(encoding='utf-8')
    return set(re.findall(r"path: '([^']+)'", text))


def test_every_todo_route_is_a_real_menu_path():
    missing = ROUTE_PATHS - _menu_paths()
    assert not missing, f'待办 route 指向菜单里不存在的页面：{sorted(missing)}'

"""测试全局配置 — 将 backend 与 tests 目录加入 sys.path"""
import sys
import os
import atexit
import tempfile
from pathlib import Path

# 在任何应用模块导入前覆盖业务工作区，不能复用外部传入的目录。
if any(name in sys.modules for name in ("database", "main", "workspace")):
    raise RuntimeError("测试隔离建立过晚：应用已加载，请通过独立测试进程运行。")
from test_support.runtime import OwnedTestWorkspace
_test_workspace = OwnedTestWorkspace()
os.environ.update(_test_workspace.environment())
sys.pycache_prefix = os.environ['PYTHONPYCACHEPREFIX']
tempfile.tempdir = os.environ["TMPDIR"]
_test_engines = set()
from sqlalchemy import event
from sqlalchemy.engine import Engine


def _remember_test_engine(connection):
    _test_engines.add(connection.engine)


event.listen(Engine, 'engine_connect', _remember_test_engine)


def _cleanup_test_workspace():
    import logging
    for engine in _test_engines:
        engine.dispose()
    logging.shutdown()
    _test_workspace.close()


atexit.register(_cleanup_test_workspace)

collect_ignore_glob = ["*_(1).py"]


def pytest_configure(config):
    config.option.basetemp = str(_test_workspace.root / "pytest-tmp")
    if config.pluginmanager.hasplugin('cacheprovider'):
        config.inicfg["cache_dir"] = str(_test_workspace.root / "pytest-cache")

BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "backend")
BACKEND_DIR = os.path.abspath(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# tests 目录本身需在 sys.path，使 tests/integration、tests/transaction 等
# 子目录中 `from helpers import ...` / `from factories import ...` 这类
# 裸导入可被解析（tests/helpers.py、tests/factories.py 位于此目录）。
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

import workspace
workspace.ensure_workspace()

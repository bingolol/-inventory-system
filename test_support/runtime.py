"""为一次测试创建自有工作区、运行身份及独立文件位置。"""

import json
import os
from pathlib import Path
import tempfile
import uuid
import shutil

# 跨测试工作区共享的字节码缓存目录名（#127-A）。
PYCACHE_MARKER = "inventory-test-pycache"
# 在模块导入时求值一次：tests/conftest.py 随后会把 tempfile.tempdir 指向工作区内的
# tmp，晚求值会让缓存目录退化成"每个工作区一份"，等于没共享。
_SYSTEM_TEMP_ROOT = Path(tempfile.gettempdir()).resolve()


def shared_pycache_dir() -> str:
    """返回可跨工作区复用的 pyc 目录；不需要共享时返回空串。

    - 缓存不放在工作区内：工作区结束时被 rmtree，缓存活不过一次测试就毫无收益。
    - 不同 worktree 的源码绝对路径不同，CPython 按源码路径镜像存放 pyc，互不覆盖。
    - 失效判据仍是 CPython 的「源码 mtime（秒级）+ size」校验，与仓库里 __pycache__
      同一套语义；同一秒内改动且字节数不变的编辑不会被识别，排查这类可疑现象时设
      INVENTORY_TEST_PYCACHE_SHARED=0 退回每工作区独立缓存（每个重子进程多约 4 秒冷编译）。
    """
    if os.environ.get("INVENTORY_TEST_PYCACHE_SHARED", "1") == "0":
        return ""
    inherited = os.environ.get("PYTHONPYCACHEPREFIX", "")
    if Path(inherited).name == PYCACHE_MARKER:
        # 嵌套测试进程（launcher 层会再跑一个 pytest 子进程）沿用父进程已设的前缀：
        # 子进程的 TMP 已指向父工作区，重新求值得会把缓存算进父工作区里、随父工作区被删。
        return inherited
    return str(_SYSTEM_TEMP_ROOT / PYCACHE_MARKER)


class OwnedTestWorkspace:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="inventory-test-")).resolve()
        self._created_root = self.root
        self._closed = False
        self.run_id = uuid.uuid4().hex
        self.marker = self.root / ".inventory-test-workspace.json"
        self.marker.write_text(json.dumps({"run_id": self.run_id, "root": str(self.root)}), encoding="utf-8")
        (self.root / "tmp").mkdir()

    def environment(self):
        return {**os.environ, "INVENTORY_WORKSPACE": str(self.root),
                "INVENTORY_TEST_MODE": "1", "INVENTORY_TEST_RUN_ID": self.run_id,
                "SKIP_HARD_CONSTRAINTS": "1", "PYTHONIOENCODING": "utf-8",
                "MCP_ACCOUNT_ID": "", "MCP_INSTANCE_ID": "", "MCP_LEDGER_UID": "",
                "PYTHONPYCACHEPREFIX": shared_pycache_dir() or str(self.root / "pycache"),
                "COVERAGE_FILE": str(self.root / ".coverage"),
                "NO_PROXY": "127.0.0.1,localhost",
                "HYPOTHESIS_STORAGE_DIRECTORY": str(self.root / "hypothesis"),
                "TMP": str(self.root / "tmp"), "TEMP": str(self.root / "tmp"),
                "TMPDIR": str(self.root / "tmp")}

    def close(self):
        if self._closed:
            return
        ownership = json.loads(self.marker.read_text(encoding="utf-8"))
        if ownership != {"run_id": self.run_id, "root": str(self.root)}:
            raise RuntimeError("测试工作区标记改变，停止自动清理。")
        if self.root != self._created_root.resolve():
            raise RuntimeError("测试工作区位置改变，停止自动清理。")
        shutil.rmtree(self.root)
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


def run_owned_synthetic_child(script: str | Path, *, timeout: int = 120):
    """Launch a test's own assertions in its uniquely owned synthetic runtime.

    Each caller must assert both exit status and the business-specific evidence
    from its child. Shared setup does not combine or omit any scenario.
    """
    import subprocess
    import sys

    script = Path(script).resolve()
    root = Path(__file__).resolve().parents[1]
    assert script.is_relative_to(root / "tests" / "launcher")
    with OwnedTestWorkspace() as work:
        env = work.environment()
        env["PYTHONPATH"] = os.pathsep.join(str(root / rel) for rel in ("backend", "tests", "."))
        return subprocess.run([sys.executable, "-B", str(script), "--synthetic-child"],
                              cwd=root, env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout)

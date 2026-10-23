"""为一次测试创建自有工作区、运行身份及独立文件位置。"""

import json
import os
from pathlib import Path
import tempfile
import uuid
import shutil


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
                "MCP_ACCOUNT_ID": "", "MCP_INSTANCE_ID": "",
                "PYTHONPYCACHEPREFIX": str(self.root / "pycache"),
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

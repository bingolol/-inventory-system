"""launcher 层运行时卫生护栏（#127 落地后的回归护栏）。

两条各锁一个已实测的行为：
1. 子进程超时保险（#127-C）：本层每个用例都另起子进程跑真实后端/前端工具链，
   没有 timeout 的 subprocess.run 一旦子进程卡住（端口占用、服务不退出、node 挂在
   IPC），整层会无限等待，full 层看不出卡在哪条。用静态解析检查，不执行被检文件。
2. 字节码缓存共享（#127-A）：缓存必须落在工作区之外且两次工作区取到同一目录，
   否则工作区被 rmtree 时缓存一起消失，复用收益归零（实测每个重子进程多 ~4 秒）。
"""

import ast
import os
from pathlib import Path
import unittest

from test_support.runtime import OwnedTestWorkspace, shared_pycache_dir

LAUNCHER_DIR = Path(__file__).resolve().parent
# 门槛：低于该数量说明扫描范围失效（文件搬家或被排除），不能让护栏空转通过
MIN_SCANNED_FILES = 7
MIN_SCANNED_CALLS = 10


def _subprocess_calls(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                and func.value.id == "subprocess" \
                and func.attr in {"run", "check_output", "check_call", "call"}:
            yield node


class SubprocessTimeoutGuardTests(unittest.TestCase):
    def test_every_subprocess_call_in_launcher_layer_has_timeout(self):
        scanned = sorted(LAUNCHER_DIR.glob("test_*.py"))
        self.assertGreaterEqual(len(scanned), MIN_SCANNED_FILES,
                                f"扫描到的测试文件过少，护栏可能已失效：{[p.name for p in scanned]}")
        total = 0
        offenders = []
        for path in scanned:
            for node in _subprocess_calls(path):
                total += 1
                if "timeout" not in {kw.arg for kw in node.keywords}:
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertGreaterEqual(total, MIN_SCANNED_CALLS,
                                f"仅扫到 {total} 处子进程调用，护栏可能已失效")
        self.assertEqual(offenders, [], f"缺少 timeout 的子进程调用：{offenders}")


class SharedPycacheTests(unittest.TestCase):
    def test_pycache_prefix_is_shared_and_outside_workspace(self):
        # 默认行为断言：显式清掉排查用的开关，避免外部设了 INVENTORY_TEST_PYCACHE_SHARED=0
        # 时把"按设计回退"误判成共享失效
        token = os.environ.pop("INVENTORY_TEST_PYCACHE_SHARED", None)
        self.addCleanup(self._restore_flag, token)
        with OwnedTestWorkspace() as first, OwnedTestWorkspace() as second:
            first_prefix = Path(first.environment()["PYTHONPYCACHEPREFIX"])
            second_prefix = Path(second.environment()["PYTHONPYCACHEPREFIX"])
            self.assertEqual(first_prefix, second_prefix,
                             "两次测试工作区拿到了不同的字节码缓存目录，pyc 无法复用")
            self.assertNotIn(first.root, first_prefix.parents,
                             "字节码缓存在工作区内，会随工作区 rmtree 一起被删")
            self.assertNotIn(second.root, second_prefix.parents,
                             "字节码缓存在工作区内，会随工作区 rmtree 一起被删")
            self.assertEqual(first_prefix.name, "inventory-test-pycache")
            self.assertEqual(shared_pycache_dir(), str(first_prefix))

    @staticmethod
    def _restore_flag(token):
        if token is not None:
            os.environ["INVENTORY_TEST_PYCACHE_SHARED"] = token

    def test_shared_pycache_falls_back_to_workspace_when_disabled(self):
        with OwnedTestWorkspace() as runtime:
            token = os.environ.get("INVENTORY_TEST_PYCACHE_SHARED")
            os.environ["INVENTORY_TEST_PYCACHE_SHARED"] = "0"
            try:
                prefix = Path(runtime.environment()["PYTHONPYCACHEPREFIX"])
            finally:
                if token is None:
                    os.environ.pop("INVENTORY_TEST_PYCACHE_SHARED", None)
                else:
                    os.environ["INVENTORY_TEST_PYCACHE_SHARED"] = token
            self.assertTrue(prefix.is_relative_to(runtime.root),
                            "关掉共享后必须退回本工作区内的独立缓存，才能随工作区清理")
            self.assertEqual(prefix, runtime.root / "pycache")


if __name__ == "__main__":
    unittest.main()

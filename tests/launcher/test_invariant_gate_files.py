"""启动不变量门禁的文件存在性分支（#385）

源码布局（tests/ 目录存在）下钉文件被挪走或删除必须拒绝启动，
不许静默降级成 warning；打包部署布局（安装包只带 backend/，无 tests/）
显式跳过不变量测试，静态扫描与 ruff 检查照常。

只测文件存在性分支与 pytest 子进程的接线，不真跑两个钉文件——
通过路径由 launcher 真实重启用例与钉文件本体各自覆盖。
"""
import os
import subprocess

import pytest

import main


def test_源码布局缺钉文件拒绝启动(monkeypatch):
    monkeypatch.setattr(
        main, "INVARIANT_TEST_FILES", ("tests/invariants/test_not_there.py",))
    failures = []
    monkeypatch.setattr(main, "_record_startup_failure",
                        lambda reason, hint: failures.append(reason))
    with pytest.raises(SystemExit) as exited:
        main._run_invariant_test_gate(main.PROJECT_ROOT)
    assert exited.value.code == 1
    assert failures, "缺钉文件必须先记 startup failure 再退出"
    assert "拒绝启动" in failures[0]


def test_打包布局跳过不变量门禁(monkeypatch):
    def _no_run(*args, **kwargs):
        raise AssertionError("打包布局不应启动 pytest 子进程")

    monkeypatch.setattr(subprocess, "run", _no_run)
    monkeypatch.setattr(main.os.path, "isdir", lambda p: False)
    assert main._run_invariant_test_gate(main.PROJECT_ROOT) is None


def test_钉文件接线_两个真实文件进入子进程(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        seen["kwargs"] = kwargs

        class R:
            returncode = 0
            stdout = "3 passed"
            stderr = ""

        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    main._run_invariant_test_gate(main.PROJECT_ROOT)

    files = [os.path.normpath(a) for a in seen["cmd"] if str(a).endswith(".py")]
    assert sorted(files) == sorted([
        os.path.normpath(os.path.join(main.PROJECT_ROOT, "tests", "invariants",
                                      "test_truth_source_invariants.py")),
        os.path.normpath(os.path.join(main.PROJECT_ROOT, "tests", "invariants",
                                      "test_error_channels.py")),
    ]), f"子进程应收两个钉文件，实得 {files}"
    assert seen["kwargs"].get("timeout") == 60, "子进程必须保留 60s 超时防线"

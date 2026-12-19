"""版本号必须能对应到具体代码（#403）

用户要「知道自己用的版本细节号」。判据三条：
1. 版本号来自构建时写入的 build_version，不是各处手写的常量；
2. /api/health 返回完整版本信息，验收时一查就知道跑的是哪个提交；
3. 界面上显示的版本与后端是同一份，不在前端另写一个。

反例（原状）：侧栏写死 v2.0、FastAPI 写死 1.0.0、package.json 写死 1.0.0，
三者互不相干，也没有任何一处能说出对应哪个提交。
"""
import re
import subprocess
import sys
from pathlib import Path


import build_version

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_版本号含提交号与构建日期():
    version = build_version.version_string()
    info = build_version.BUILD_INFO
    assert re.fullmatch(r"v\d+\.\d+\.0\+\d{8}\.[0-9a-f]{7,40}(\.dirty)?", version), (
        f"版本号格式应为 v主.构建.0+日期.提交号，实得 {version}")
    assert info["commit"] and info["commit"] != "dev", "版本号必须带真实提交号"
    assert re.fullmatch(r"\d{8}", info["date"]), "构建日期应为 YYYYMMDD"


def test_health返回完整版本信息():
    """验收时用 curl /api/health 就能确认跑的是哪个构建。"""
    from main import app

    route = next((r for r in app.routes if getattr(r, "path", "") == "/api/health"), None)
    assert route is not None, "缺 /api/health 端点"
    payload = build_version.version_payload()
    for key in ("version", "commit", "commit_full", "build_date", "built_at", "dirty"):
        assert key in payload, f"/api/health 的版本信息缺字段 {key}"
    assert payload["version"] == build_version.version_string()


def test_主版本只有一个来源():
    """主版本写在 backend/version.py，构建脚本与运行时都从那里读。"""
    namespace: dict = {}
    exec((REPO_ROOT / "backend" / "version.py").read_text(encoding="utf-8"), namespace)
    assert namespace["MAJOR_VERSION"] == build_version.BUILD_INFO["major"], (
        "build_version 的主版本与 version.py 不一致；"
        "版本号应只有一个来源，不能在两处各写一份")


def test_前端不写死版本号():
    """侧栏原本写死 v2.0；版本必须从服务读取，否则界面会说谎。"""
    layout = (REPO_ROOT / "frontend" / "src" / "components" / "Layout.vue").read_text(
        encoding="utf-8")
    assert "v2.0" not in layout, (
        "Layout.vue 不得再写死版本号；版本应取自 /api/health 的 version 字段")
    assert "lastKnownVersion" in layout, "侧栏应从实例连接模块读取服务版本"


def test_构建脚本先写版本再打包():
    """版本号是构建产物的一部分，事后补写不会进已打好的 exe。"""
    build_py = (REPO_ROOT / "build.py").read_text(encoding="utf-8")
    # 只看 main() 函数体：函数定义（def build_frontend）在文件前部，不能拿它比
    main_body = build_py[build_py.index("def main("):]
    write_at = main_body.index("write_build_version(")
    frontend_at = main_body.index("build_frontend()")
    pyinstaller_at = main_body.index("run_pyinstaller()")
    assert write_at < frontend_at, "写版本必须在构建前端之前"
    assert write_at < pyinstaller_at, "写版本必须在打包之前"


def test_版本脚本能独立运行(tmp_path):
    """构建脚本要能在干净环境跑；跑完版本号仍符合格式。

    输出指到临时目录：仓库里的 backend/build_version.py 只由真实构建改写，
    跑一遍测试不该把工作区弄脏。
    """
    tracked = REPO_ROOT / "backend" / "build_version.py"
    before = tracked.read_bytes()
    out = tmp_path / "build_version.py"
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "write_build_version.py"),
         "--build", "403", "--out", str(out)],
        cwd=REPO_ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    assert result.returncode == 0, f"写版本脚本失败：{result.stdout}{result.stderr}"
    assert "v0.403.0" in (result.stdout or ""), "版本号应包含指定的构建号"
    namespace: dict = {}
    exec(out.read_text(encoding="utf-8"), namespace)
    assert namespace["version_string"]().startswith("v0.403.0"), "输出文件应带指定的构建号"
    assert tracked.read_bytes() == before, "跑测试不得改写仓库里的 backend/build_version.py"

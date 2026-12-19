"""构建时写入版本信息（#403）

用法：
    python scripts/write_build_version.py --build 403

做的事只有一件：把「主版本 + 构建号 + 提交号 + 构建日期」写进
`backend/build_version.py` 的 BUILD_INFO，让界面、/api/health 与 exe 属性
读到同一份版本。版本号因此不需要任何人手工维护，也不会与实际代码脱节。

构建号取发布票号（如 #403 → 403）；不传时取当前 HEAD 的提交数，
保证每次提交后重新构建的版本号仍然唯一。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
TARGET = BACKEND / "build_version.py"


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{(result.stderr or '').strip()}")
    return (result.stdout or "").strip()


def _worktree_dirty() -> bool:
    """构建时工作区有未提交改动 → 版本号带 dirty 标记，免得把脏代码当正式版。"""
    result = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    return bool((result.stdout or "").strip())


def read_major() -> str:
    """主版本只从 backend/version.py 读，不在这里另存一份。"""
    namespace: dict = {}
    exec((BACKEND / "version.py").read_text(encoding="utf-8"), namespace)
    major = str(namespace.get("MAJOR_VERSION") or "").strip()
    if not major:
        raise SystemExit("backend/version.py 缺 MAJOR_VERSION")
    return major


def build_number_from_history() -> str:
    """没指定构建号时用提交数：每次提交后重建的版本号仍然唯一。"""
    try:
        return _git("rev-list", "--count", "HEAD")
    except RuntimeError:
        return "0"


def write(build: str | None, target: Path | None = None) -> dict:
    """把版本信息写到 target；缺省写 backend/build_version.py，只有真实构建走缺省。"""
    major = read_major()
    commit_full = _git("rev-parse", "HEAD")
    commit = commit_full[:8]
    number = build or build_number_from_history()
    now = datetime.now()
    info = {
        "major": major,
        "build": str(number),
        "commit": commit,
        "commit_full": commit_full,
        "date": now.strftime("%Y%m%d"),
        "built_at": now.isoformat(timespec="seconds"),
        "dirty": _worktree_dirty(),
    }

    (target or TARGET).write_text(_render(info), encoding="utf-8")
    return info


def _render(info: dict) -> str:
    return f'''"""版本信息的唯一来源（#403）

本文件由 scripts/write_build_version.py 在构建时整体重写，不要手工编辑。
主版本在 backend/version.py；构建号、提交号、日期都由构建脚本写入。
"""

BUILD_INFO = {{
    "major": {info["major"]!r},
    "build": {info["build"]!r},
    "commit": {info["commit"]!r},
    "commit_full": {info["commit_full"]!r},
    "date": {info["date"]!r},
    "built_at": {info["built_at"]!r},
    "dirty": {info["dirty"]!r},
}}


def version_string() -> str:
    """面向用户的一行版本号，形如 v0.403.0+20261210.f9376d80。"""
    info = BUILD_INFO
    suffix = f"+{{info['date']}}.{{info['commit']}}"
    if info.get("dirty"):
        suffix += ".dirty"
    return f"v{{info['major']}}.{{info['build']}}.0{{suffix}}"


def version_payload() -> dict:
    """完整版本信息：界面悬停提示与 /api/health 共用这一份。"""
    return {{
        "version": version_string(),
        "major": BUILD_INFO["major"],
        "build": BUILD_INFO["build"],
        "commit": BUILD_INFO["commit"],
        "commit_full": BUILD_INFO["commit_full"],
        "build_date": BUILD_INFO["date"],
        "built_at": BUILD_INFO["built_at"],
        "dirty": bool(BUILD_INFO.get("dirty")),
    }}
'''


def main() -> int:
    parser = argparse.ArgumentParser(description="写入构建版本信息")
    parser.add_argument("--build", default=None,
                        help="构建号，通常填发布票号（如 403）；缺省用提交数")
    parser.add_argument("--out", default=None,
                        help="输出路径；缺省写 backend/build_version.py，只有真实构建用缺省")
    options = parser.parse_args()

    target = Path(options.out) if options.out else TARGET
    info = write(options.build, target)
    version = f"v{info['major']}.{info['build']}.0+{info['date']}.{info['commit']}"
    if info["dirty"]:
        version += ".dirty"
    print(f"[OK] 版本信息已写入 {target}")
    print(f"     版本号: {version}")
    print(f"     提交:   {info['commit_full']}")
    print(f"     构建于: {info['built_at']}")
    if info["dirty"]:
        print("     [注意] 工作区有未提交改动，版本号带 dirty 标记")
    return 0


if __name__ == "__main__":
    sys.exit(main())

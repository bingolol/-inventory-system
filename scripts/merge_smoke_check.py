"""合并前干净 checkout 冒烟检查（#119 任务 2）。

背景：#118 合并时 worktree 测试全绿但主目录抓到 mcp_server/tools.py 漏提交——
worktree 测试扫的是工作区（含未提交修复），而提交进 master 的还是旧代码。
本脚本把指定 ref 的**干净 checkout**（git archive，不含任何未提交/未跟踪内容）
导出到临时目录做护栏全扫："改了没提交/漏 add"的文件在 HEAD 里是旧版，
违规立即暴露，不再依赖人工抽验。

用法：
    python scripts/merge_smoke_check.py           # 冒烟当前 HEAD
    python scripts/merge_smoke_check.py <ref>     # 冒烟指定提交/分支

退出码：0 = 通过；1 = 有违规或执行失败。
可随时回退删除本文件；不影响 pre-commit hook（#58，只查暂存区）。
"""
from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True)


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def export_tree(repo: Path, ref: str, dest: Path) -> None:
    """把 repo 中 ref 的树导出到 dest（干净 checkout，不含工作区与未跟踪内容）。"""
    result = _git("archive", "--format=tar", ref, cwd=repo)
    if result.returncode != 0:
        raise RuntimeError(f"git archive {ref} 失败：{_text(result.stderr).strip()}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as tar:
        tar.extractall(dest, filter="data")


def _ruff_f821_gate(dest: Path) -> str | None:
    """与 backend/main.py 启动硬约束同款的 Ruff F821 检查（含语法解析）。

    测试层若在 Python 3.11 下运行，3.11 专用语法不会被 pytest 拦；服务启动按
    py310 目标跑同一命令会拒绝启动。把门禁前置到合并冒烟，消除两层口径分叉。
    返回 None=通过；返回字符串=失败原因。
    """
    if not (dest / "backend").is_dir():
        return None
    try:
        result = subprocess.run(
            ["ruff", "check", "backend/", "--select", "F821", "--no-cache",
             "--output-format", "concise"],
            cwd=dest, capture_output=True, text=True, timeout=60,
        )
    except FileNotFoundError:
        return "ruff 不可用：后端启动守卫依赖它，请先安装（pip install ruff）"
    except subprocess.TimeoutExpired:
        return "Ruff F821 检查超时（>60s），按失败处理"
    if result.returncode != 0:
        return (
            "Ruff F821/语法检查未通过（与后端启动守卫同款，测试层全绿也拦）：\n"
            + result.stdout.strip()
        )
    return None


def smoke(repo: Path, ref: str) -> tuple[bool, str]:
    """对 repo 中 ref 的干净 checkout 做护栏全扫，返回 (是否通过, 报告文本)。

    护栏规则从脚本所在仓库加载（与被冒烟的仓库同源时即真实规则）。
    """
    sys.path.insert(0, str(ROOT))
    try:
        from tests.guard import allowlist, rules
    except Exception as error:  # noqa: BLE001 - 导入失败必须按检查失败处理
        return False, f"无法加载护栏规则：{error}"

    with tempfile.TemporaryDirectory(prefix="merge-smoke-") as tmp:
        dest = Path(tmp) / "checkout"
        dest.mkdir()
        try:
            export_tree(repo, ref, dest)
        except RuntimeError as error:
            return False, str(error)
        violations = rules.scan_repo(dest)
        ruff_failure = _ruff_f821_gate(dest)
        if ruff_failure:
            return False, ruff_failure

    # burn-down 条目（CLEANUP_ENTRIES）登记的是主仓库工作树的存量路径；被冒烟的
    # HEAD 若不含这些文件会全部误判为"条目过期"。条目过期与否由 test_guard 的
    # 真实扫描把关，冒烟只关心 HEAD 本身有没有未豁免违规，故忽略 stale。
    kept, _stale = allowlist.apply_allowlist(violations, allowlist.CLEANUP_ENTRIES)
    # 与 pre_commit_check / test_guard 同一语义：REVIEW_ACKNOWLEDGED 是逐条显式
    # 确认的合法形态，仅 review 级可确认；未确认的（含 error 级）一律阻塞合并（#160）。
    unack, acked, stale_acked = allowlist.acknowledged(kept)
    details = [violation.render() for violation in unack]
    details.extend(
        f"[allowlist] 过期确认：{rule} {path}（违规已消失，请删除）"
        for rule, path in stale_acked
    )
    if details:
        return False, "\n".join(details)
    note = f"，{len(acked)} 处已显式确认" if acked else ""
    return True, (
        f"HEAD({ref}) 干净 checkout 护栏全扫 0 违规"
        f"（{len(rules.RULE_META)} 条规则{note}）"
    )


def _worktree_dirty_hint() -> str:
    result = _git("status", "--porcelain")
    count = len([line for line in _text(result.stdout).splitlines() if line.strip()])
    if count:
        return f"提示：当前 worktree 有 {count} 项未提交/未跟踪内容，本次冒烟只覆盖已提交的 HEAD。"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="合并前干净 checkout 护栏冒烟")
    parser.add_argument("ref", nargs="?", default="HEAD", help="要冒烟的提交（默认 HEAD）")
    args = parser.parse_args()

    ok, report = smoke(ROOT, args.ref)
    print("== 合并前冒烟（干净 checkout）==")
    print(report)
    hint = _worktree_dirty_hint()
    if hint:
        print(hint)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

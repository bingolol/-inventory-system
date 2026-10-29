"""提交前检查（#58）：护栏扫描 + git diff --check + 密钥/工件扫描。

用法：
    python scripts/pre_commit_check.py              # 有暂存改动查暂存，否则查工作区
    python scripts/pre_commit_check.py --staged     # 只查暂存区（git hook 使用）
    python scripts/pre_commit_check.py --worktree   # 查工作区改动 + 未跟踪文件
    python scripts/pre_commit_check.py --install    # 安装原生 git pre-commit hook
    python scripts/pre_commit_check.py --uninstall  # 移除本脚本安装的 hook

不依赖 pre-commit / husky，不联网。检查内容：
1. 元测试护栏：tests/guard/rules.py 的全部 error 规则对真实目录 0 违规；
2. git diff --check：行尾空白、冲突标记等；
3. 密钥/工件扫描：私钥、常见 Token、疑似密钥赋值，以及数据库/测试报告/日志等不该入库的文件。

安装 hook 后每次提交约 10–20 秒；`--uninstall` 或删除 `.git/hooks/pre-commit`
即可回退。hook 文件位于 Git 公共 hooks 目录，同一仓库的多个 worktree 共用。
"""
from __future__ import annotations

import argparse
import re
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOOK_MARKER = "# inventory-system pre-commit check"
MAX_SECRET_SCAN_BYTES = 1_000_000

# 不该进入版本库的运行产物；只拦本次暂存/工作区改动，历史文件不在本脚本清理范围。
_ARTIFACT_PATTERNS = (
    (re.compile(r"(^|/)port\.txt$"), "运行期端口文件"),
    (re.compile(r"(^|/)test[_-]?report\.xml$"), "测试报告 XML"),
    (re.compile(r"(^|/)test[_-].*result.*\.json$"), "测试结果 JSON"),
    (re.compile(r"(^|/).*\.(?:db|sqlite|sqlite3)(?:-(?:journal|wal|shm))?$"), "数据库文件"),
    (re.compile(r"(^|/)(?:test-results|playwright-report[^/]*|htmlcov|\.pytest_cache|__pycache__)/"), "测试产物目录"),
    (re.compile(r"(^|/)\.coverage$"), "覆盖率文件"),
    (re.compile(r"(^|/)(?:frontend/)?test-report\.html$"), "测试报告 HTML"),
    (re.compile(r"(^|/)server\.err$"), "服务错误日志"),
    (re.compile(r".*\.(?:log|pyc|pyo)$"), "日志/字节码文件"),
)

_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"), "私钥块"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS Access Key"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "AWS 临时 Access Key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "GitHub Token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"), "GitHub PAT"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "Slack Token"),
    (re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"), "API Key (sk-)"),
    (
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|client[_-]?secret|private[_-]?key)"
            r"\b\s*[:=]\s*['\"][A-Za-z0-9_\-]{20,}['\"]"
        ),
        "疑似密钥赋值",
    ),
)
_PLACEHOLDER = re.compile(
    r"(?i)(?:example|sample|dummy|fake|changeme|change_me|your[_-]|placeholder|"
    r"x{3,}|\*{3,}|<[^>]*>|\$\{)"
)
_ENV_KEY = re.compile(r"(?i)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIAL)")
_ENV_ASSIGN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True)


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _z_paths(*args: str) -> list[str]:
    result = _git(*args)
    if result.returncode != 0:
        return []
    return [_text(item) for item in result.stdout.split(b"\0") if item]


def _staged_paths() -> list[str]:
    return _z_paths("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")


def _worktree_paths() -> list[str]:
    tracked = _z_paths("diff", "--name-only", "--diff-filter=ACMR", "HEAD", "-z")
    untracked = _z_paths("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(set(tracked) | set(untracked))


def _read_snapshot(path: str, staged: bool) -> bytes | None:
    if staged:
        result = _git("show", f":{path}")
        return result.stdout if result.returncode == 0 else None
    try:
        return (ROOT / path).read_bytes()
    except OSError:
        return None


def _artifact_hits(paths: list[str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for path in paths:
        for pattern, label in _ARTIFACT_PATTERNS:
            if pattern.search(path):
                hits.append((path, label))
                break
    return hits


def _env_secret(line: str) -> bool:
    match = _ENV_ASSIGN.match(line)
    if not match or not _ENV_KEY.search(match.group(1)):
        return False
    value = match.group(2).strip().strip("'\"")
    return len(value) >= 8 and not _PLACEHOLDER.search(value)


def find_secret_issues(path: str, text: str) -> list[tuple[int, str]]:
    """返回 (行号, 类别)；只报类别，不回显密钥值。"""
    issues: list[tuple[int, str]] = []
    is_env = Path(path).name.startswith(".env")
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        for pattern, label in _SECRET_PATTERNS:
            if pattern.search(line) and not _PLACEHOLDER.search(line):
                issues.append((line_no, label))
                break
        else:
            if is_env and _env_secret(line):
                issues.append((line_no, "疑似 .env 密钥值"))
    return issues


def _secret_hits(paths: list[str], staged: bool) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in paths:
        data = _read_snapshot(path, staged)
        if data is None or len(data) > MAX_SECRET_SCAN_BYTES or b"\0" in data[:8192]:
            continue
        for line_no, label in find_secret_issues(path, _text(data)):
            hits.append((path, line_no, label))
    return hits


def check_guard() -> tuple[bool, str]:
    try:
        from tests.guard import rules
    except Exception as error:  # noqa: BLE001 - 导入失败必须按检查失败处理
        return False, f"无法加载护栏规则：{error}"
    violations = rules.scan_repo(ROOT)
    if violations:
        return False, "\n".join(violation.render() for violation in violations)
    return True, f"0 处违规（{len(rules.RULE_META)} 条 error 规则）"


def check_diff(staged: bool) -> tuple[bool, str]:
    commands = [["diff", "--cached", "--check"]]
    if not staged:
        commands.append(["diff", "--check"])
    output: list[str] = []
    ok = True
    for args in commands:
        result = _git(*args)
        text = _text(result.stdout + result.stderr).strip()
        if result.returncode != 0:
            ok = False
            if text:
                output.append(text)
    return ok, "\n".join(output)


def _hooks_dir() -> Path:
    result = _git("rev-parse", "--git-path", "hooks")
    raw = _text(result.stdout).strip()
    if result.returncode != 0 or not raw:
        raise RuntimeError("无法定位 Git hooks 目录，请确认当前目录是 Git 仓库")
    path = Path(raw)
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


def install_hook() -> int:
    hook = _hooks_dir() / "pre-commit"
    if hook.exists():
        existing = _text(hook.read_bytes())
        if HOOK_MARKER not in existing:
            print(f"已有非本脚本安装的 pre-commit hook，拒绝覆盖：{hook}")
            return 1
    content = (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        "# 卸载：python scripts/pre_commit_check.py --uninstall\n"
        "root=$(git rev-parse --show-toplevel) || exit 1\n"
        'exec python "$root/scripts/pre_commit_check.py" --staged\n'
    )
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(content, encoding="utf-8", newline="\n")
    try:
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    print(f"已安装 pre-commit hook：{hook}")
    print("回退：python scripts/pre_commit_check.py --uninstall")
    return 0


def uninstall_hook() -> int:
    hook = _hooks_dir() / "pre-commit"
    if not hook.exists():
        print(f"未安装 pre-commit hook：{hook}")
        return 0
    if HOOK_MARKER not in _text(hook.read_bytes()):
        print(f"现有 hook 不是本脚本安装的，拒绝删除：{hook}")
        return 1
    hook.unlink()
    print(f"已移除 pre-commit hook：{hook}")
    return 0


def run_checks(staged: bool) -> int:
    paths = _staged_paths() if staged else _worktree_paths()
    mode = "暂存区" if staged else "工作区改动 + 未跟踪文件"
    print(f"== 提交前检查（{mode}，{len(paths)} 个文件）==")

    failures = 0
    ok, detail = check_guard()
    print(f"\n[护栏扫描] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_diff(staged)
    print(f"\n[git diff --check] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    artifact_hits = _artifact_hits(paths)
    print(f"\n[工件扫描] {'通过' if not artifact_hits else '失败'}")
    for path, label in artifact_hits:
        print(f"  {path}：{label}（运行产物不应入库）")
    failures += 0 if not artifact_hits else 1

    secret_hits = _secret_hits(paths, staged)
    print(f"\n[密钥扫描] {'通过' if not secret_hits else '失败'}")
    for path, line_no, label in secret_hits:
        print(f"  {path}:{line_no}：{label}")
    failures += 0 if not secret_hits else 1

    if failures:
        print(f"\n检查未通过：{failures} 项失败。修复后重跑，或用 --uninstall 回退 hook。")
        return 1
    print("\n全部通过。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="提交前检查：护栏扫描 + git diff --check + 密钥/工件扫描")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="只检查暂存区（git hook 使用）")
    mode.add_argument("--worktree", action="store_true", help="检查工作区改动 + 未跟踪文件")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true", help="安装原生 git pre-commit hook")
    action.add_argument("--uninstall", action="store_true", help="移除本脚本安装的 hook")
    options = parser.parse_args()

    if options.install:
        try:
            return install_hook()
        except RuntimeError as error:
            print(error)
            return 1
    if options.uninstall:
        try:
            return uninstall_hook()
        except RuntimeError as error:
            print(error)
            return 1

    staged = options.staged
    if not options.staged and not options.worktree:
        staged = bool(_staged_paths())
        if not staged:
            print("提示：暂存区为空，改为检查工作区改动。")
    return run_checks(staged)


if __name__ == "__main__":
    sys.exit(main())

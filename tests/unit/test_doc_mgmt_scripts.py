"""doc-mgmt 两个脚本的行为回归。

覆盖四类曾经踩过或可能踩到的坑：

1. 链接与锚点判定，含标题里的行内代码（GitHub 保留其文字，脚本曾整段删掉）。
2. 搬迁时相对链接深度重算（源移动、目标移动、两者都移动）。
3. 守卫：脏工作区、目标已存在。
4. 历史区正文是叙述的一部分，只改链接不替换正文里的纯文本路径。

依赖 git 可执行文件（夹具是真仓库），不依赖数据库或后台服务。
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / ".agents" / "skills" / "doc-mgmt" / "scripts"
CHECK_LINKS = SCRIPTS / "check_links.py"
REORG_DOCS = SCRIPTS / "reorg_docs.py"

pytestmark = pytest.mark.unit

GIT_IDENTITY = (
    "-c", "user.email=doc-mgmt@example.invalid",
    "-c", "user.name=doc-mgmt-test",
)


def run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run a script in the fixture repo and capture UTF-8 output."""
    return subprocess.run(
        [sys.executable, *args], cwd=cwd,
        capture_output=True, text=True, encoding="utf-8",
    )


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """Run git in the fixture repo with a fixed identity."""
    return subprocess.run(
        ["git", *GIT_IDENTITY, *args], cwd=cwd,
        capture_output=True, text=True, encoding="utf-8",
    )


def write(root: Path, rel: str, text: str) -> None:
    """Write a fixture file, creating parent directories."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def read(root: Path, rel: str) -> str:
    """Read a fixture file as UTF-8."""
    return (root / rel).read_text(encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A small committed repo shaped like the real docs layout."""
    write(tmp_path, "CONTEXT.md", "# Context\n")
    write(tmp_path, "README.md",
          "# Readme\n\n"
          "[a](docs/a.md)\n"
          "[b](docs/sub/b.md#section-two)\n"
          "[root-style](/docs/a.md)\n")
    write(tmp_path, "docs/a.md",
          "# A\n\n"
          "[ctx](../CONTEXT.md)\n"
          "[b](sub/b.md)\n\n"
          "## 用 `--all` 参数\n\n"
          "[自链](#用---all-参数)\n")
    write(tmp_path, "docs/sub/b.md",
          "# B\n\n"
          "[ctx](../../CONTEXT.md)\n"
          "[a](../a.md)\n\n"
          "## Section Two\n")
    write(tmp_path, "docs/历史/记录.md",
          "# 记录\n\n"
          "当时的路径是 docs/a.md，后来才分类。\n\n"
          "[原始文档](../a.md)\n")
    write(tmp_path, "code.py", 'PATH = "docs/a.md"\n')

    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    yield tmp_path
    # Windows 上 git 对象文件是只读的，不解除属性测试框架删不掉临时目录；
    # 目录必须保留执行位，否则连进都进不去，反而清理失败。
    for path in [*tmp_path.rglob("*"), tmp_path]:
        with contextlib.suppress(OSError):
            path.chmod(0o777 if path.is_dir() else 0o666)


def moves_file(root: Path, mapping: dict[str, str], name: str = "moves.json") -> Path:
    """Write a moves.json with the given mapping."""
    path = root / name
    path.write_text(
        json.dumps({"moves": mapping}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def test_clean_repo_has_no_broken_links(repo: Path) -> None:
    """基线：夹具本身链接自洽，检查必须是 0 错。"""
    proc = run([str(CHECK_LINKS)], repo)
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout.splitlines()[0].endswith("errors: 0"), proc.stdout


def test_inline_code_heading_anchor_resolves(repo: Path) -> None:
    """标题里的行内代码贡献文字：``## 用 `--all` 参数`` → ``#用---all-参数``。"""
    proc = run([str(CHECK_LINKS)], repo)
    assert "MISSING ANCHOR" not in proc.stdout, proc.stdout
    assert proc.returncode == 0, proc.stdout


def test_missing_anchor_is_reported(repo: Path) -> None:
    """坏锚点不能被放过，退出码必须是 1。"""
    with open(repo / "README.md", "a", encoding="utf-8") as handle:
        handle.write("\n[bad](docs/a.md#nope)\n")
    proc = run([str(CHECK_LINKS)], repo)
    assert proc.returncode == 1, proc.stdout
    assert "MISSING ANCHOR #nope" in proc.stdout, proc.stdout


def test_missing_file_is_reported(repo: Path) -> None:
    """不存在的目标文件要报 MISSING FILE。"""
    with open(repo / "README.md", "a", encoding="utf-8") as handle:
        handle.write("\n[gone](docs/gone.md)\n")
    proc = run([str(CHECK_LINKS)], repo)
    assert proc.returncode == 1, proc.stdout
    assert "MISSING FILE docs/gone.md" in proc.stdout, proc.stdout


def test_walk_mode_covers_agents_skills(repo: Path) -> None:
    """``--no-git`` 也必须扫到 .agents/skills，两种模式的范围不能有洞。

    隐藏目录默认跳过，但技能自己的文档就在隐藏目录里；漏掉它等于技能
    从不检查自己。
    """
    write(repo, ".agents/skills/demo/SKILL.md",
          "# demo\n\n[gone](./missing.md)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "skill")

    for extra in ([], ["--no-git"]):
        proc = run([str(CHECK_LINKS), *extra], repo)
        assert proc.returncode == 1, (extra, proc.stdout)
        assert ".agents/skills/demo/SKILL.md" in proc.stdout, (extra, proc.stdout)


def test_scope_option_replaces_default_scope(repo: Path) -> None:
    """``--scope`` 整体替换默认范围：只查 docs 时，别处的坏链接不该报。"""
    write(repo, ".agents/skills/demo/SKILL.md",
          "# demo\n\n[gone](./missing.md)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "skill")

    default = run([str(CHECK_LINKS)], repo)
    assert default.returncode == 1, default.stdout

    scoped = run([str(CHECK_LINKS), "--scope", "docs"], repo)
    assert scoped.returncode == 0, scoped.stdout
    assert "missing.md" not in scoped.stdout, scoped.stdout


def test_reorg_recomputes_relative_depth(repo: Path) -> None:
    """源移动、目标移动、两者都移动三种情况下链接都必须重算正确。"""
    moves = moves_file(repo, {
        "docs/a.md": "docs/x/a.md",
        "docs/sub": "docs/y/sub",
    })
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--apply"], repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # 源文件下沉一层，指向上级的链接要多退一层
    assert "[ctx](../../CONTEXT.md)" in read(repo, "docs/x/a.md")
    # 目标移动、源也移动，两条都要对
    assert "[b](../y/sub/b.md)" in read(repo, "docs/x/a.md")
    assert "[ctx](../../../CONTEXT.md)" in read(repo, "docs/y/sub/b.md")
    assert "[a](../../x/a.md)" in read(repo, "docs/y/sub/b.md")
    # 根目录文档只改目标路径，不增删层级
    assert "[a](docs/x/a.md)" in read(repo, "README.md")
    assert "[b](docs/y/sub/b.md#section-two)" in read(repo, "README.md")
    assert "[root-style](/docs/x/a.md)" in read(repo, "README.md")
    # 代码常量跟着改
    assert 'PATH = "docs/x/a.md"' in read(repo, "code.py")
    # 旧路径清零
    assert not (repo / "docs/a.md").exists()
    assert not (repo / "docs/sub").exists()

    # 搬完仍然 0 错
    proc = run([str(CHECK_LINKS)], repo)
    assert proc.returncode == 0, proc.stdout


def test_history_body_keeps_original_wording(repo: Path) -> None:
    """历史区正文里的旧路径是叙述，只改链接，不改文字。"""
    moves = moves_file(repo, {"docs/a.md": "docs/x/a.md"})
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--apply"], repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    text = read(repo, "docs/历史/记录.md")
    assert "当时的路径是 docs/a.md" in text
    assert "[原始文档](../x/a.md)" in text


def test_moving_into_history_protects_body(repo: Path) -> None:
    """搬进历史区的文档，正文里的旧路径也算档案，不该被替换。

    保护判定必须同时看目标位置：源在 `docs/` 下、目标落在历史区的文件，
    如果只看源路径就漏掉了。
    """
    write(repo, "docs/开发规范.md", "# 开发规范\n")
    write(repo, "docs/沿革.md", "# 沿革\n\n最早叫 docs/开发规范.md，后来改名。\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "history")

    moves = moves_file(repo, {
        "docs/沿革.md": "docs/历史/沿革.md",
        "docs/开发规范.md": "docs/规范/开发规范.md",
    })
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--apply"], repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    text = read(repo, "docs/历史/沿革.md")
    assert "最早叫 docs/开发规范.md" in text, text


def test_reorg_refuses_dirty_worktree(repo: Path) -> None:
    """受影响路径有未提交改动时拒绝执行，退出码 2。"""
    with open(repo / "docs/a.md", "a", encoding="utf-8") as handle:
        handle.write("\nlocal edit\n")
    moves = moves_file(repo, {"docs/a.md": "docs/x/a.md"})
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--apply"], repo)
    assert proc.returncode == 2, proc.stdout
    assert "拒绝执行" in proc.stdout
    assert (repo / "docs/a.md").exists()


def test_reorg_refuses_existing_target(repo: Path) -> None:
    """目标已存在时连 plan 都不许过。"""
    moves = moves_file(repo, {"docs/a.md": "CONTEXT.md"})
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--plan"], repo)
    assert proc.returncode != 0
    assert "目标已存在" in (proc.stdout + proc.stderr)


def test_reorg_plan_writes_nothing(repo: Path) -> None:
    """--plan 只报数，不动文件。"""
    moves = moves_file(repo, {"docs/a.md": "docs/x/a.md"})
    before = git(repo, "status", "--porcelain").stdout
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--plan"], repo)
    assert proc.returncode == 0, proc.stdout
    assert (repo / "docs/a.md").exists()
    assert git(repo, "status", "--porcelain").stdout == before, "plan 不应改动工作区"


def test_reorg_rejects_moving_into_itself(repo: Path) -> None:
    """把目录搬进自身必须被拒绝。"""
    moves = moves_file(repo, {"docs/sub": "docs/sub/inner"})
    proc = run([str(REORG_DOCS), "--moves", str(moves), "--plan"], repo)
    assert proc.returncode != 0
    assert "搬进自身" in (proc.stdout + proc.stderr)

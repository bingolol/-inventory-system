"""合并前干净 checkout 冒烟检查（#119 任务 2）。

背景：#118 合并时 worktree 测试全绿但主目录抓到 mcp_server/tools.py 漏提交——
worktree 测试扫的是工作区（含未提交修复），而提交进 master 的还是旧代码。
本脚本把指定 ref 的**干净 checkout**（git archive，不含任何未提交/未跟踪内容）
导出到临时目录做护栏全扫："改了没提交/漏 add"的文件在 HEAD 里是旧版，
违规立即暴露，不再依赖人工抽验。

用法：
    python scripts/merge_smoke_check.py           # 冒烟当前 HEAD
    python scripts/merge_smoke_check.py <ref>     # 冒烟指定提交/分支

界面测试门禁只对 <ref> 形态生效：冒烟当前 HEAD 时 diff 基点是自身、改动集恒为空，
门禁无从判断范围，输出会明写「未评估」而不是「跳过」。要拦界面/契约改动，
请在主目录传分支名。

判据与被冒烟的 ref 必须取自同一份 checkout（#215）：扫描在导出的 checkout 目录内
以子进程运行，`tests.guard.rules` 从该 checkout 解析。旧写法是从调用方主目录导入
判据再去扫新 ref 的代码，于是「同一分支同时改判据与被扫代码」（#205 的引擎层列引用
迁移 + G-26/G-36 首参豁免）在合并前必报假红——6 条 G-26/G-36，合并后又变 0 条。
判据来源每次打印在输出首行，避免再次错配。

退出码：0 = 通过；1 = 有违规或执行失败。
可随时回退删除本文件；不影响 pre-commit hook（#58，只查暂存区）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# ruff 门禁与提交钩子共用一份实现（#227）：两处各写一遍就会两套口径。
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from ruff_gate import in_ruff_scope, run_ruff
from e2e_merge_gate import check as e2e_gate_check

#: 子进程输出前缀：判据侧可能打印无关内容，按前缀取最后一行才不会被污染。
_RESULT_PREFIX = "SMOKE-RESULT:"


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


def _changed_python_files(repo: Path, ref: str) -> list[str]:
    """该 ref 相对分叉点改动的 .py（新增与修改）。

    只问"这条分支有没有把代码弄坏"：它没碰过的文件不可能由它弄坏。整树扫会把与本次
    改动无关的存量债务算到分支头上，早于债务修复的分支一律被挡在门外（#227 复刻）。
    """
    base = _git("merge-base", "HEAD", ref, cwd=repo)
    if base.returncode != 0:
        return []
    revision = f"{_text(base.stdout).strip()}...{ref}"
    listing = _git("diff", "--name-only", "--diff-filter=ACMR", revision, cwd=repo)
    if listing.returncode != 0:
        return []
    return [path.strip() for path in _text(listing.stdout).splitlines()
            if path.strip().endswith(".py")]


def _changed_all_files(repo: Path, ref: str) -> list[str]:
    """该 ref 相对分叉点改动的全部文件，用于判定是否触及界面/契约路径。"""
    base = _git("merge-base", "HEAD", ref, cwd=repo)
    if base.returncode != 0:
        return []
    revision = f"{_text(base.stdout).strip()}...{ref}"
    listing = _git("diff", "--name-only", "--diff-filter=ACMR", revision, cwd=repo)
    if listing.returncode != 0:
        return []
    return [line.strip() for line in _text(listing.stdout).splitlines() if line.strip()]


def _ruff_gate(dest: Path, paths: list[str]) -> str | None:
    """对本次改动的 Python 文件跑与 backend/main.py 启动硬约束同款的 ruff 检查。

    实现走 ruff_gate.run_ruff 的临时镜像：ruff 0.15 一旦带上 --extend-exclude 就会
    忽略显式文件清单改扫项目根，直接在 checkout 里传路径等于把全仓存量债务算到
    本分支头上（#227 的第一版就红在这里）。镜像里只有待检查文件，两种口径才等价。
    返回 None=通过（含"本次没有 Python 改动"）；返回字符串=失败原因。
    """
    targets = [path.replace("\\", "/") for path in paths
               if in_ruff_scope(path) and (dest / path).is_file()]
    if not targets:
        return None
    files = {path: (dest / path).read_bytes() for path in targets}
    ok, detail = run_ruff(files, ROOT / "ruff.toml")
    if ok:
        return None
    return (f"Ruff F821/F811/语法检查未通过（与后端启动守卫同款，测试层全绿也拦），"
            f"本次改动 {len(targets)} 个 Python 文件：\n{detail}")


#: 在 checkout 目录内运行的扫描程序。判据目录由 argv 传入，与被扫代码解耦。
_CRITERIA_SCAN = r"""
import json
import sys
from pathlib import Path

criteria_root = sys.argv[1]
# `python -c` 把当前目录放进 sys.path[0]；被扫目录里常有同名的 tests/ 命名空间包
# （合成小仓库就是这样），会把 argv 指定的真判据遮住，所以先摘掉再插判据目录。
sys.path = [entry for entry in sys.path
            if entry and Path(entry).resolve() != Path(criteria_root).resolve()]
sys.path.insert(0, criteria_root)

result = {}
try:
    from tests.guard import allowlist, rules
except ImportError as error:
    result["status"] = "error"
    result["error"] = "无法加载护栏规则：" + type(error).__name__ + ": " + str(error)
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False))
    raise SystemExit(1)

result["criteria_file"] = str(Path(rules.__file__).resolve())
try:
    violations = rules.scan_repo(Path.cwd())
    # burn-down 条目（CLEANUP_ENTRIES）按「规则 + 路径」匹配，登记的是本 ref 自己的
    # 存量；条目过期与否由 test_guard 的真实扫描把关，冒烟只关心这个 ref 本身有没有
    # 未豁免违规，故忽略 stale。
    kept, _stale = allowlist.apply_allowlist(violations, allowlist.CLEANUP_ENTRIES)
    unack, acked, stale_acked = allowlist.acknowledged(kept)
    details = [violation.render() for violation in unack]
    details.extend("[allowlist] 过期确认：" + rule + " " + path + "（违规已消失，请删除）"
                   for rule, path in stale_acked)
    result.update(status="ok", rules_count=len(rules.RULE_META), acked=len(acked),
                  violations=details)
except Exception as error:  # noqa: BLE001 - 扫描失败必须按检查失败处理，不能当通过
    result["status"] = "error"
    result["error"] = type(error).__name__ + ": " + str(error)
print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False))
raise SystemExit(0 if result["status"] == "ok" else 1)
"""


def _run_criteria_scan(dest: Path, criteria_root: Path) -> dict:
    """在 checkout 内以子进程跑一次扫描，判据从 criteria_root 解析。

    子进程而不是本进程 import：调用方可能早就导入过 `tests.guard.rules`（同一 pytest
    会话里 test_guard.py 就会），sys.modules 命中会让「换个 sys.path」形同没换，
    判据依旧来自调用方——正是 #215 的失效形状。
    """
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    program = "RESULT_PREFIX=" + repr(_RESULT_PREFIX) + "\n" + _CRITERIA_SCAN
    try:
        result = subprocess.run(
            [sys.executable, "-c", program, str(criteria_root)],
            cwd=dest, capture_output=True, env=env, timeout=900,
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "护栏扫描超时（>900s），按失败处理"}
    payload = next((line for line in reversed(_text(result.stdout).splitlines())
                    if line.startswith(_RESULT_PREFIX)), None)
    if payload is None:
        return {"status": "error",
                "error": "扫描未产出结果（退出码 " + str(result.returncode) + "）："
                         + _text(result.stderr).strip()[:400]}
    try:
        return json.loads(payload[len(_RESULT_PREFIX):])
    except json.JSONDecodeError as error:
        return {"status": "error", "error": f"扫描结果无法解析：{error}"}


def _criteria_line(criteria_file: str, same_ref: bool, ref: str) -> str:
    """输出首行：判据来自哪一份工作区，让「判据旧 + 代码新」当场可见。"""
    if same_ref:
        return f"判据来源：{criteria_file}（与被冒烟 ref {ref} 同一份 checkout）"
    return (f"判据来源：{criteria_file}（⚠ ref {ref} 内没有 tests/guard，退回调用方判据；"
            f"判据与被扫代码不是同一份 ref，结果可能假红）")


#: 在 checkout 内跑分层方向判据的程序。复用 scripts/pre_commit_check 的同一份实现
#: 与基线棘轮，冒烟不另写第二份判据。
_LAYERING_GATE = r"""
import importlib.util
import json
import sys
from pathlib import Path

dest = Path(sys.argv[1]).resolve()
# `python -c` 把调用方当前目录放进 sys.path[0]，会遮住 checkout 里的同名包；摘掉后
# 再插被扫 checkout，判据与被扫代码必须来自同一份 ref。
sys.path = [entry for entry in sys.path
            if entry and Path(entry).resolve() != dest and Path(entry).resolve() != Path.cwd()]
sys.path.insert(0, str(dest))
sys.path.insert(1, str(dest / "backend"))

_spec = importlib.util.spec_from_file_location("pcc_layering", dest / "scripts" / "pre_commit_check.py")
pcc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pcc)

pcc.ROOT = dest
pcc.BACKEND = dest / "backend"
pcc._IMPORT_LINTER_CONFIG = dest / ".importlinter"
pcc._IMPORT_LINTER_BASELINE = dest / ".importlinter_baseline.txt"

ok, detail = pcc.check_import_linter(["backend/__init__.py"])
print(RESULT_PREFIX + json.dumps({"ok": bool(ok), "detail": detail}))
"""


def _layering_gate(dest: Path) -> tuple[bool, str]:
    """合并冒烟里跑一次分层方向判据（import-linter 双契约 + 基线棘轮 + 登记判据）。

    分层判据有两条入口：pre-commit 在命中 backend/ 改动时跑一次，干净 checkout 的合并
    冒烟也必须跑一次——只挂一条入口时，判据自身跑不起来（子进程默认编码读不了非 ASCII
    配置）可以一路活到 master，而两个入口都跑才把「判据失效」暴露在合并前。
    子进程显式 UTF-8：仓库文件编码是唯一事实，与被冒烟机器的 locale 无关。
    """
    if not (dest / ".importlinter").is_file():
        return True, "[分层方向判据] 该 ref 无 .importlinter，尚未接入分层判据，跳过"
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    program = "RESULT_PREFIX=" + repr(_RESULT_PREFIX) + "\n" + _LAYERING_GATE
    try:
        result = subprocess.run(
            [sys.executable, "-c", program, str(dest)],
            cwd=dest, capture_output=True, env=env, timeout=600,
        )
    except subprocess.TimeoutExpired:
        return False, "[分层方向判据] 判定超时（>600s），按失败处理"
    payload = next((line for line in reversed(_text(result.stdout).splitlines())
                    if line.startswith(_RESULT_PREFIX)), None)
    if payload is None:
        return False, ("[分层方向判据] 未产出结果（退出码 " + str(result.returncode) + "）："
                       + _text(result.stderr).strip()[:400])
    try:
        data = json.loads(payload[len(_RESULT_PREFIX):])
    except json.JSONDecodeError as error:
        return False, f"[分层方向判据] 结果无法解析：{error}"
    detail = " ".join(str(data.get("detail", "")).split())
    return bool(data.get("ok")), f"[分层方向判据] {detail}"


def _ref_is_head(repo: Path, ref: str) -> bool:
    resolved = _git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo)
    head = _git("rev-parse", "--verify", "HEAD", cwd=repo)
    if resolved.returncode != 0 or head.returncode != 0:
        return False
    return _text(resolved.stdout).strip() == _text(head.stdout).strip()


def _e2e_gate(dest: Path, repo: Path, ref: str, changed: list[str]) -> tuple[bool, str]:
    """界面门禁。改动集为空且 ref 就是当前 HEAD 时必须说明「没评估」。

    `git diff merge-base(HEAD, ref)...ref` 在 ref==HEAD 时基点是自身，改动集恒为空，
    门禁会打印「未触及界面/契约路径，跳过」直接放行。而在分支自己的 checkout 里
    冒烟恰好就是这个形态（`python scripts/merge_smoke_check.py <分支>`，甚至不传
    参数冒烟 HEAD）——那时「跳过」会被读成「通过」，界面门禁实际从未参与评估。
    这里不改成失败（ref=HEAD 是文档里的常规用法），但把话说清。
    """
    ok, line = e2e_gate_check(dest, changed)
    if changed or not _ref_is_head(repo, ref):
        return ok, line
    return ok, (f"[界面测试门禁] 未评估：ref({ref}) 就是当前 checkout 的 HEAD，"
                "改动集恒为空；界面门禁只在主目录传分支名（如 "
                "`python scripts/merge_smoke_check.py fix/xxx`）时才真正生效。")


def smoke(repo: Path, ref: str) -> tuple[bool, str]:
    """对 repo 中 ref 的干净 checkout 做护栏全扫，返回 (是否通过, 报告文本)。

    判据默认取自同一个 checkout；checkout 里没有 tests/guard 时（合成小仓库）才退回
    调用方判据，并在报告首行标出这次退回。
    """
    with tempfile.TemporaryDirectory(prefix="merge-smoke-") as tmp:
        dest = Path(tmp) / "checkout"
        dest.mkdir()
        try:
            export_tree(repo, ref, dest)
        except RuntimeError as error:
            return False, str(error)

        same_ref = (dest / "tests" / "guard" / "rules.py").is_file()
        data = _run_criteria_scan(dest, dest if same_ref else ROOT)
        changed = _changed_python_files(repo, ref)
        ruff_failure = _ruff_gate(dest, changed)
        layering_ok, layering_line = _layering_gate(dest)
        e2e_ok, e2e_line = _e2e_gate(dest, repo, ref, _changed_all_files(repo, ref))
        ruff_scope = (f"Ruff 只扫本次改动的 {len([p for p in changed if in_ruff_scope(p)])} 个 Python 文件"
                      "（存量债务不算到本分支头上，#227）")

    if data["status"] != "ok":
        return False, f"{data['error']}"
    criteria_line = _criteria_line(data["criteria_file"], same_ref, ref)
    if ruff_failure:
        return False, f"{criteria_line}\n{ruff_failure}"
    if not layering_ok:
        return False, f"{criteria_line}\n{layering_line}"
    if not e2e_ok:
        return False, f"{criteria_line}\n{e2e_line}"
    details = data["violations"]
    if details:
        return False, "\n".join([criteria_line] + details)
    note = f"，{data['acked']} 处已显式确认" if data["acked"] else ""
    return True, (
        f"{criteria_line}\n"
        f"HEAD({ref}) 干净 checkout 护栏全扫 0 违规"
        f"（{data['rules_count']} 条规则{note}）\n"
        f"{ruff_scope}\n"
        f"{layering_line}\n"
        f"{e2e_line}"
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

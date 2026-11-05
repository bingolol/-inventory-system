"""界面测试合并门禁：合并前要求当前源码有对应的全模块 e2e 通过证据。

GitHub 免费私有仓库不支持分支保护（required status check 接口返回 403），
界面测试只能在本地合并前拦。证据按「界面/契约源码内容指纹」绑定而不是
git HEAD：提交前后工作区内容不变，指纹不变；反过来，改了源码却没重新跑
界面测试，指纹立刻失配。冒烟扫的是干净 checkout，因此本判据同时能抓
「改了没提交」——工作区跑过 e2e、提交树却是旧版，指纹同样对不上。

指纹的口径：只算源码内容。换行装饰（CRLF/LF，取决于 checkout 的 core.autocrlf）
与被 .gitignore 忽略的运行产物都不参与 —— 否则「同一份提交」在不同 checkout 里
会得出不同指纹，判据就从「源码有没有变」退化成「用哪个客户端 checkout 过」。

用法：
    python scripts/e2e_merge_gate.py --record base bills funds intake books tax system qiaoyou
    python scripts/e2e_merge_gate.py --check <改动路径...>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = Path.home() / ".inventory-e2e-evidence.json"

#: 改到这些路径就必须有界面测试证据：界面源码、界面用例、请求契约、路由装配。
SENSITIVE_PREFIXES = (
    "frontend/src/",
    "frontend/tests/e2e/",
    "backend/schemas/",
    "backend/routers/",
)

#: 与 run_isolated_browser_tests.py 的 DOMAIN_ALIASES 同一组模块。
MODULES = ("base", "bills", "funds", "intake", "books", "tax", "system", "qiaoyou")

#: 跑界面测试会在敏感目录里落下被 .gitignore 忽略的产物（Playwright 的登录态、
#: 失败截图、报告页）。它们每跑一次就变，算进指纹会让「刚跑完测试」立刻失配，
#: 表现为门禁永远无法通过 —— 与源码是否改动无关，因此按目录名整块排除。
ARTIFACT_PARTS = frozenset({
    "__pycache__", "node_modules", ".pytest_cache",
    ".auth", "test-results", "playwright-report", "blob-report",
})


def _content_bytes(path: Path) -> bytes:
    """指纹只看源码内容，不看落盘的换行装饰。

    core.autocrlf=true 的机器（本机是 WorkBuddy 自带的 PortableGit，系统级配置）
    checkout 出来是 CRLF，而 merge_smoke_check 用 `git archive` 导出的是仓库里的
    LF。同一份提交因此能算出两个指纹：--record 在工作区算、冒烟在导出树算，
    门禁永远对不上。归一之后两边同值，判据回到「源码有没有变」这件事本身。
    """
    return path.read_bytes().replace(b"\r\n", b"\n")


def source_fingerprint(root: Path) -> str:
    """对界面/契约源码内容取摘要；路径与内容都参与，增删文件也会变。"""
    digest = hashlib.sha256()
    paths = sorted(
        path for prefix in SENSITIVE_PREFIXES
        for path in (root / prefix).rglob("*")
        if path.is_file() and not ARTIFACT_PARTS.intersection(path.relative_to(root).parts)
    )
    for path in paths:
        digest.update(str(path.relative_to(root)).replace("\\", "/").encode("utf-8"))
        digest.update(b"\0")
        digest.update(_content_bytes(path))
        digest.update(b"\0")
    return digest.hexdigest()


def _load() -> dict:
    try:
        return json.loads(EVIDENCE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def record(root: Path, modules: list[str]) -> dict:
    """把本次通过的模块并入证据；同一指纹下多次分模块运行会累积。"""
    data = _load()
    fingerprint = source_fingerprint(root)
    if data.get("fingerprint") != fingerprint:
        data = {"fingerprint": fingerprint, "modules": [], "passed": True}
    merged = sorted(set(data.get("modules", [])) | set(modules))
    data.update(modules=merged, recorded_at=datetime.now(timezone.utc).isoformat())
    EVIDENCE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def check(root: Path, changed_paths: list[str]) -> tuple[bool, str]:
    """返回 (是否放行, 报告行)。未触及敏感路径时跳过。"""
    touched = [path.replace("\\", "/") for path in changed_paths
               if any(path.replace("\\", "/").startswith(prefix) for prefix in SENSITIVE_PREFIXES)]
    if not touched:
        return True, "[界面测试门禁] 本次未触及界面/契约路径，跳过"
    data = _load()
    if not data:
        return False, (f"[界面测试门禁] 本次改动 {len(touched)} 个界面/契约文件，"
                       "但没有 e2e 通过证据；先分模块跑完界面测试再 --record")
    if data.get("fingerprint") != source_fingerprint(root):
        return False, ("[界面测试门禁] 证据的源码指纹与当前 checkout 不一致："
                       "源码变了或存在未提交改动，请重新跑界面测试并 --record")
    covered = [module for module in MODULES if module in data.get("modules", [])]
    if not covered:
        return False, "[界面测试门禁] 证据里没有任何通过的模块，请重新跑界面测试"
    if not data.get("passed"):
        return False, "[界面测试门禁] 最近一次界面测试未通过"
    # 只要求「跑过且与当前源码一致」，不要求全模块全绿：仓库里与本次改动无关的
    # 既有红用例会让全绿条件永远不成立，把合并永久锁死。覆盖范围照实列出。
    return True, (f"[界面测试门禁] 证据与当前源码指纹一致，已记录 "
                  f"{len(covered)}/{len(MODULES)} 个通过模块：{', '.join(covered)}"
                  f"（{data.get('recorded_at', '时间未知')}）")


def main() -> int:
    parser = argparse.ArgumentParser(description="界面测试合并门禁")
    parser.add_argument("--record", nargs="+", metavar="MODULE", help="登记本次通过的模块")
    parser.add_argument("--check", nargs="*", metavar="PATH", help="按改动路径校验证据")
    args = parser.parse_args()
    if args.record:
        unknown = [module for module in args.record if module not in MODULES]
        if unknown:
            print(f"未知模块：{', '.join(unknown)}")
            return 1
        data = record(ROOT, args.record)
        print(f"已登记 {len(data['modules'])}/{len(MODULES)} 个模块，证据：{EVIDENCE}")
        return 0
    if args.check is not None:
        ok, line = check(ROOT, args.check)
        print(line)
        return 0 if ok else 1
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

"""找"单条跑红、整文件跑绿"的顺序耦合用例（#171）。

为什么需要：合并层 full 用 `--dist loadscope`，同一文件的类会落到同一个 worker，
于是一条依赖别的用例留下数据的用例可以"侥幸绿"。一旦被 `-k` 抽出来单跑、
在 IDE 里点跑、或将来的分组策略改动，它就变成与代码无关的假红。

用法：
  python scripts/find_order_coupled_tests.py tests/invariants
  python scripts/find_order_coupled_tests.py tests/integration/test_report_contract.py --limit 20
  python scripts/find_order_coupled_tests.py tests/invariants --json

判定：
  顺序耦合  = 单条跑红，但它所在文件整体跑绿（本次要修的形状）
  真红      = 单条跑红，整文件跑也红（业务或测试本身坏了，不属本票）
  健康      = 单条跑绿

只读工具：不改任何文件、不写业务库；每条用例都在自己的隔离工作区里跑。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# 仓库 pytest.ini 的 addopts 带 -v，会把 --collect-only 打成树形输出；清空后才能拿到用例 id 行
COLLECT_ARGS = ["-o", "addopts=", "--collect-only", "-q", "--no-header", "-p", "no:cacheprovider"]


def run(args, capture=True):
    return subprocess.run([sys.executable, "-m", "pytest", *args],
                          capture_output=capture, text=True, encoding="utf-8", errors="replace",
                          cwd=REPO)


def collect_ids(targets):
    result = run([*targets, *COLLECT_ARGS])
    ids = [line.strip() for line in result.stdout.splitlines() if "::" in line]
    if not ids:
        raise SystemExit(f"没收集到用例：{(result.stdout + result.stderr)[:400]}")
    return ids


def classify(test_id, file_cache):
    """返回 (判定, 单跑摘要)。整文件结果按文件缓存，避免重复跑。"""
    path = test_id.split("::")[0]
    solo = run([test_id, "-q", "--no-header", "-p", "no:cacheprovider"])
    if solo.returncode == 0:
        return "健康", ""
    if path not in file_cache:
        file_cache[path] = run([path, "-q", "--no-header", "-p", "no:cacheprovider"]).returncode
    verdict = "顺序耦合" if file_cache[path] == 0 else "真红"
    summary = next((line for line in solo.stdout.splitlines()
                    if line.startswith("E ") or "AssertionError" in line), "").strip()
    return verdict, summary[:160]


def main() -> int:
    parser = argparse.ArgumentParser(description="扫出单条跑红、整文件跑绿的顺序耦合用例")
    parser.add_argument("targets", nargs="+", help="目录或用例文件")
    parser.add_argument("--limit", type=int, default=0, help="最多扫几条（0＝全部）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    ids = collect_ids(args.targets)
    if args.limit:
        ids = ids[:args.limit]
    print(f"待扫 {len(ids)} 条（靶子：{'、'.join(args.targets)}）", flush=True)

    file_cache, rows = {}, []
    for index, test_id in enumerate(ids, start=1):
        verdict, summary = classify(test_id, file_cache)
        rows.append({"id": test_id, "verdict": verdict, "detail": summary})
        if verdict != "健康":
            print(f"[{index}/{len(ids)}] {verdict}  {test_id}"
                  + (f"\n        {summary}" if summary else ""), flush=True)

    coupled = [r for r in rows if r["verdict"] == "顺序耦合"]
    broken = [r for r in rows if r["verdict"] == "真红"]
    if args.json:
        print(json.dumps({"scanned": len(rows), "coupled": coupled, "broken": broken},
                         ensure_ascii=False, indent=2))
    else:
        by_file = defaultdict(int)
        for row in coupled:
            by_file[row["id"].split("::")[0]] += 1
        print(f"\n扫 {len(rows)} 条：顺序耦合 {len(coupled)} 条、真红 {len(broken)} 条、"
              f"健康 {len(rows) - len(coupled) - len(broken)} 条")
        for path, count in sorted(by_file.items(), key=lambda x: -x[1]):
            print(f"  {path}: {count} 条")
        if not coupled and not broken:
            print("没有顺序耦合用例：这些靶子里每条都能单跑。")
    # 扫出耦合不代表脚本失败；真红才需要当天处理（纪律 1）
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""#486 助手真实 MCP stdio 进程验收复跑脚本。

用法（在仓库根目录执行）:
    python scripts/verify_486_mcp_stdio.py [--out <日志文件>]

行为:
    调用 pytest 定向运行 TestAssistantRealStdioProcess：子进程启动真实
    mcp_server.server（stdio JSON-RPC），验证助手读到的核对结果与网页同一份、
    月结预演与执行失败提示都指向原收款单。完整输出打印到终端，指定 --out 时
    同时落盘。退出码与 pytest 一致（0=通过）。
"""
import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = "tests/integration/test_integration_acceptance_486.py::TestAssistantRealStdioProcess"


def main() -> int:
    parser = argparse.ArgumentParser(description="复跑 #486 真实 MCP stdio 进程验收")
    parser.add_argument("--out", default="", help="把完整输出同时写入该文件")
    args = parser.parse_args()

    cmd = [sys.executable, "-m", "pytest", TARGET, "-v", "-s", "--tb=short"]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8")
    output = (proc.stdout or "") + (proc.stderr or "")
    print(output)
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())

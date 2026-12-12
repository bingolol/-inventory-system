"""Ruff 门禁的共用实现：提交钩子与合并冒烟调同一个函数，避免两套口径（#227）。

为什么必须"把待检查内容落到临时目录再扫"，而不是直接把文件路径交给 ruff：
ruff 0.15 实测一旦带上 --extend-exclude，就会**忽略显式传入的文件清单、改扫整个
项目根**（`--force-exclude` 单独用不会）。所以排除项不能和真实路径混在一条命令里；
镜像目录里只有待检查的那几个文件，全项目扫描与按文件扫描才等价。
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

#: 语法错不用显式选：ruff 的 invalid-syntax 诊断与 --select 无关（#226 实测）。
#: F401 基线 0：改动文件里出现未使用导入即拦。副作用导入（导入即注册）写 noqa 注释加原因，
#: 再导出用 `X as X` 冗余别名，两者都是显式声明，不靠门禁放行。
RUFF_SELECT = "F821,F811,F401"
RUFF_TIMEOUT_SECONDS = 60
#: 参与检查的顶层目录；范围外的 .py（如前端里的脚本）不动。
RUFF_SCOPES = ("backend/", "tests/", "scripts/", "mcp_server/")
#: 归档脚本不参与打包与运行；.qoder 下是并行会话的同一份代码副本，会重复计数。
#: 与 ruff.toml 的 extend-exclude 同源，由用例钉住不漂移。
RUFF_EXCLUDED_PARTS = (".qoder", "**/ARCHIVE")
RUFF_FIX_HINT = (
    "  修法：invalid-syntax=同行塞了两条语句或括号未闭合，改完先 "
    "python -m py_compile <文件>；F821=名字没定义，通常是漏 import 或删代码时"
    "把定义一起带走；F811=同名重复定义把前一个遮住了；"
    "F401=导入没人用，直接删；导入即注册的副作用导入写 `# noqa: F401` 并注明原因，"
    "故意再导出用 `X as X`。"
)


def in_ruff_scope(path: str) -> bool:
    return path.replace("\\", "/").endswith(".py") and path.replace("\\", "/").startswith(RUFF_SCOPES)


def run_ruff(files: dict[str, bytes], config: Path) -> tuple[bool, str]:
    """检查给定内容；返回 (是否通过, 失败详情)。

    files 的键用仓库相对路径，输出里的路径也保持仓库相对形状。
    配置只在存在时传 --config：ruff 对不存在的路径直接报错退出，
    而测试用的合成小仓库就没有 ruff.toml。
    """
    if not files:
        return True, ""
    with tempfile.TemporaryDirectory(prefix="inventory-ruff-") as tmp:
        staging = Path(tmp)
        for rel, data in files.items():
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        exclusions = [item for part in RUFF_EXCLUDED_PARTS
                      for item in ("--extend-exclude", part)]
        command = ["ruff", "check", "--no-cache", "--force-exclude",
                   "--output-format", "concise", "--select", RUFF_SELECT, *exclusions]
        if config.is_file():
            command += ["--config", str(config)]
        command += sorted(files)
        try:
            result = subprocess.run(command, cwd=staging, capture_output=True,
                                    text=True, timeout=RUFF_TIMEOUT_SECONDS)
        except FileNotFoundError:
            return False, ("ruff 不可用：本步骤与后端启动守卫、合并冒烟共用它。"
                           "先 pip install ruff 再提交，不要用 --no-verify 绕过。")
        except subprocess.TimeoutExpired:
            return False, f"ruff 检查超过 {RUFF_TIMEOUT_SECONDS} 秒，按失败处理。"
        if result.returncode == 0:
            return True, ""
        return False, (result.stdout or result.stderr).strip() + "\n" + RUFF_FIX_HINT

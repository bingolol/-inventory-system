"""PyInstaller 入口 — 按包名导入 server。

server.py 用 `from . import tools` 这类相对导入，直接把它当脚本入口会被当成
顶层 `__main__`，相对导入无从解析；这里按包名导入，行为与 `python -m mcp_server.server` 一致。
"""
import asyncio

from mcp_server.server import main


if __name__ == "__main__":
    asyncio.run(main())

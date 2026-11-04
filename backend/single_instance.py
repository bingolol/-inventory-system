"""单实例保护 — 防止多个进程同时访问同一个 SQLite 数据库。

原理：Uvicorn 启动时独占 8000 端口。在启动前先探测端口：
- 端口空闲 → 正常启动
- 端口已占用 → 说明已有实例在运行，打印友好提示并退出

无需锁文件、无需清理、跨平台零依赖。
"""
import socket
import sys


def check(host: str = "127.0.0.1", port: int = 8000) -> None:
    """探测端口是否已被占用。若已占用则提示用户并退出。

    host 跟 backend/main.py 实际绑定的地址保持一致（由调用方传入），
    探测的地址和要绑的地址不是同一个，单实例保护就会看漏。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((host, port))
        s.close()
    except OSError:
        s.close()
        print()
        print("=" * 60)
        print("  进销存管理系统 已在运行中")
        print(f"  端口 {port} 已被占用，请先关闭已运行的实例后再启动")
        print("=" * 60)
        print()
        sys.exit(1)

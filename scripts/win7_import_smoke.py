"""Win7 发布链依赖冒烟：在目标机逐项 import 发布链二进制依赖并落报告。

用法：PyInstaller 打出的 onefile 冒烟 exe 拷到 Win7 机器，双击或 cmd 运行。
输出：exe 同目录 win7_smoke_report.txt（UTF-8），控制台只打 ASCII 结果。
退出码：0 全部通过；1 存在失败项（报告里逐项给 traceback）。
"""
import os
import sys
import traceback


CHECK_MODULES = [
    "pydantic",
    "pydantic_core",
    "greenlet",
    "sqlalchemy",
    "fastapi",
    "uvicorn",
    "multipart",
    "httpx",
    "openpyxl",
    "xlrd",
    "xlwt",
    "xlutils",
    "pypdf",
    "yaml",
    "webview",
    "clr",
]

# pywebview 的 Windows 后端走 pythonnet(clr) 加载 WinForms/WebView2，
# 只有显式 import 平台模块才能真正验到 .NET 链路，仅 import webview 验不到。
EXTRA_IMPORTS = [
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]


def main():
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    log_path = os.path.join(exe_dir, "win7_smoke_report.txt")
    lines = []
    failures = []

    is_64bit = sys.maxsize > 2 ** 32
    lines.append("python=%s" % sys.version.replace("\n", " "))
    lines.append("platform=%s arch=%s" % (sys.platform, "x64" if is_64bit else "x86"))

    try:
        import sqlite3

        lines.append("sqlite=%s" % sqlite3.sqlite_version)
    except Exception:
        failures.append("sqlite3")
        lines.append("FAIL sqlite3")
        lines.append(traceback.format_exc(limit=8).rstrip())

    for mod in CHECK_MODULES + EXTRA_IMPORTS:
        try:
            m = __import__(mod)
            lines.append("OK %s %s" % (mod, getattr(m, "__version__", "") or ""))
        except Exception:
            failures.append(mod)
            lines.append("FAIL %s" % mod)
            lines.append(traceback.format_exc(limit=8).rstrip())

    lines.append(
        "RESULT=%s failures=%s"
        % ("PASS" if not failures else "FAIL", ",".join(failures) or "-")
    )
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("RESULT:", "PASS" if not failures else "FAIL")
    print("report:", log_path)
    sys.exit(0 if not failures else 1)


if __name__ == "__main__":
    main()

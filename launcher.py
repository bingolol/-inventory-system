"""进销存管理系统 - 启动器

PyInstaller 打包入口脚本。双击运行时：
1. 初始化工作区目录（%APPDATA%/进销存管理系统）
2. 检测端口冲突，自动选择可用端口（8000~8099）
3. 将选定端口写入 port.txt（供外部工具读取）
4. 启动 FastAPI 后端服务（后台线程）
5. 打开 pywebview 原生窗口访问系统

注意：使用 OS 原生 WebView2 渲染，无需安装浏览器。
"""

import sys
import os
import socket
import threading
import time
import logging
from pathlib import Path
import traceback

# 将 backend 目录加入 Python 路径
if getattr(sys, 'frozen', False):
    _base = sys._MEIPASS
    sys.path.insert(0, os.path.join(_base, 'backend'))
else:
    _base = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(_base, 'backend'))

DEFAULT_PORT = 8000
MAX_PORT_TRIES = 100


def setup_logging():
    """配置日志输出"""
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=[
            logging.StreamHandler()
        ]
    )


def is_port_available(port: int) -> bool:
    """检测指定端口是否可用（未被其他进程监听）"""
    for host in ('127.0.0.1', '0.0.0.0'):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((host, port))
            except OSError:
                return False
    return True


def find_available_port(start: int = DEFAULT_PORT, max_tries: int = MAX_PORT_TRIES) -> int:
    """从 start 端口开始，逐个检测直到找到可用端口"""
    for port in range(start, start + max_tries):
        if is_port_available(port):
            return port
    raise RuntimeError(
        f"在端口 {start}~{start + max_tries - 1} 范围内未找到可用端口，"
        f"请检查是否有其他程序占用或手动指定端口（设置环境变量 INVENTORY_PORT）"
    )


def save_port(port: int):
    """将运行端口写入工作区 port.txt 文件"""
    import workspace
    port_path = workspace.get_port_path()
    try:
        with open(port_path, 'w', encoding='utf-8') as f:
            f.write(str(port))
        logger = logging.getLogger("launcher")
        logger.info(f"端口信息已写入: {port_path} (port={port})")
    except Exception as e:
        logging.getLogger("launcher").warning(f"写入端口文件失败: {e}")


def wait_for_server(port: int, timeout: int = 30, *, expected_identity=None):
    """等待后端服务就绪，轮询 /api/health"""
    import urllib.request
    url = f"http://127.0.0.1:{port}/api/health"
    start = time.time()
    while time.time() - start < timeout:
        if expected_identity is not None:
            # 只访问回环地址；其他端口若已经被占用，不能当作当前账套。
            from instance_identity import probe_backend
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
            if probe_backend(expected_identity, url, opener=opener):
                return
        else:
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                pass
        time.sleep(0.5)
    raise TimeoutError(f"后端服务启动超时（{timeout}s）")


def _ensure_std_streams():
    """console=False (PyInstaller) 下 sys.stdout/stderr 可能是 None。

    必须在任何后端模块 import 之前补上：backend/main.py 在模块顶层就要拿
    sys.stdout.buffer 包 UTF-8 StreamHandler，先 import 再补流会直接
    AttributeError，表现为「双击打不开、只报启动超时」。
    uvicorn 的 ColourizedFormatter 也会调用 sys.stderr.isatty()。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')


def run_backend(port: int):
    """在后台线程中运行 uvicorn 后端服务"""
    _ensure_std_streams()

    import workspace
    import uvicorn
    from main import KEEP_ALIVE_TIMEOUT_SECONDS, app

    # 确保工作区目录存在
    workspace.ensure_workspace()

    # 添加文件日志
    log_path = workspace.get_log_path()
    file_handler = logging.FileHandler(log_path, encoding='utf-8')
    file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s'))
    logging.getLogger().addHandler(file_handler)

    logger = logging.getLogger("launcher")
    logger.info("=" * 50)
    logger.info("进销存管理系统启动中...")
    logger.info(f"工作区目录: {workspace.get_workspace_root()}")
    logger.info(f"数据库路径: {workspace.get_db_path()}")
    logger.info(f"服务端口: {port}")
    logger.info("=" * 50)

    # 将选定端口写入文件
    save_port(port)

    # 自定义 log_config，绕过 uvicorn 默认的 ColourizedFormatter
    log_config = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": logging.Formatter,
                "fmt": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            },
            "access": {
                "()": logging.Formatter,
                "fmt": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        },
    }

    # 启动 uvicorn。keep-alive 超时沿用 backend/main.py 的口径（#236）：
    # 不设就落 uvicorn 默认 5 秒，界面晾过 5 秒后复用连接会被服务端关掉，
    # 下一次取数直接吃 socket hang up——打包版桌面用户走的就是这条入口。
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info", log_config=log_config,
                timeout_keep_alive=KEEP_ALIVE_TIMEOUT_SECONDS)


def _write_crash_log(error_msg: str):
    """将致命错误写入日志文件和桌面崩溃报告"""
    import workspace

    # 1. 写入工作区日志
    try:
        workspace.ensure_workspace()
        log_path = workspace.get_log_path()
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(f"\n{'='*50}\n[致命错误] {error_msg}\n{'='*50}\n")
    except Exception:
        pass

    # 2. 在桌面写入崩溃报告
    try:
        desktop = os.path.join(os.environ.get('USERPROFILE', os.path.expanduser('~')), 'Desktop')
        crash_file = os.path.join(desktop, '进销存管理系统_启动失败.txt')
        with open(crash_file, 'w', encoding='utf-8') as f:
            f.write(f"进销存管理系统启动失败\n")
            f.write(f"{'='*50}\n")
            f.write(f"错误信息:\n{error_msg}\n")
            f.write(f"{'='*50}\n")
            f.write(f"\n如需帮助，请将此文件发送给技术支持。\n")
            f.write(f"日志文件位置: {workspace.get_log_path()}\n")
    except Exception:
        pass


def _pause_if_console() -> None:
    """只在有真实控制台时等回车。

    打包版 console=False，sys.stdin 可能是 None 或不可读：这时 input() 会永久阻塞，
    进程卡死不退出（任务管理器里也杀不掉），用户只看到一个打不开的程序。
    有控制台时保留等回车，方便命令行运行的人看到报错。
    """
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return
        input("\n按回车键退出...")
    except (EOFError, OSError, ValueError, AttributeError):
        # 读不到输入不是故障：报错已经写进日志与桌面崩溃报告
        return


def _read_startup_failure() -> str:
    """读取后端写下的启动失败原因（backend/main.py _record_startup_failure）

    后端线程里的 sys.exit(1) 打断不了 wait_for_server，主线程只知道端口没起来。
    真因由后端写进工作区 startup_error.txt，这里取回来一起报，别让人对着
    「启动超时」猜是端口问题还是判据问题。
    """
    try:
        import workspace
        path = workspace.get_startup_error_path()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
    except Exception as error:  # noqa: BLE001 - 读不到原因不能盖掉超时本身
        logging.getLogger("launcher").warning(f"读取启动失败原因失败: {error}")
    return ""


def _clear_startup_failure() -> None:
    """启动前清掉上一次的失败原因，免得旧文件被当成本次的结论。"""
    try:
        import workspace
        path = workspace.get_startup_error_path()
        if os.path.exists(path):
            os.remove(path)
    except Exception as error:  # noqa: BLE001 - 清理失败不影响启动流程
        logging.getLogger("launcher").warning(f"清理启动失败记录失败: {error}")


def _show_portable_error(reason: str) -> None:
    """单文件模式为无控制台程序；启动前出错时直接提示，不初始化账本。"""
    import ctypes
    logging.getLogger("launcher").error(reason)
    ctypes.windll.user32.MessageBoxW(None, reason, "进销存：单文件版启动失败", 0x10)


def _portable_workspace():
    import workspace
    from instance_identity import InstanceMismatchError, get_runtime_identity, probe_backend
    from urllib.request import ProxyHandler, build_opener

    selected = Path(workspace.get_workspace_root())
    identity = get_runtime_identity()
    port_file = Path(workspace.get_port_path())
    if port_file.is_file():
        try:
            port = int(port_file.read_text(encoding='utf-8').strip())
        except (OSError, ValueError):
            port = None
        if port is not None and 1 <= port <= 65535:
            try:
                active = probe_backend(
                    identity, f"http://127.0.0.1:{port}/api/health",
                    opener=build_opener(ProxyHandler({})).open,
                )
            except (InstanceMismatchError, ValueError):
                active = False  # 陈旧端口可能已被其他服务占用；不复用其连接。
            if active:
                raise RuntimeError("这套账本已有进销存在运行，请回到现有窗口或先关闭它。")
    return selected, identity


def main():
    """主入口：检测端口 → 启动后端 → 打开原生窗口"""
    _ensure_std_streams()
    setup_logging()
    logger = logging.getLogger("launcher")
    runtime = selected_workspace = expected_identity = None
    if getattr(sys, 'frozen', False):
        try:
            from portable_support import prepare_renderer
            runtime = prepare_renderer(Path(_base))
            if runtime is not None:
                import webview as portable_webview
                portable_webview.settings['WEBVIEW2_RUNTIME_PATH'] = str(runtime)
                # WebView2 也会读取环境；确保内置版本和所选账套的浏览器数据路径一致。
                os.environ["WEBVIEW2_BROWSER_EXECUTABLE_FOLDER"] = str(runtime)
                selected_workspace, expected_identity = _portable_workspace()
        except Exception as exc:
            _show_portable_error(f"无法准备单文件版运行环境：{exc}")
            return 1

    # ── 1. 确定端口 ──
    env_port = os.environ.get('INVENTORY_PORT')
    if env_port:
        try:
            selected_port = int(env_port)
            if runtime is not None and not 1 <= selected_port <= 65535:
                raise ValueError(env_port)
            logger.info(f"使用环境变量指定端口: {selected_port}")
        except ValueError:
            logger.error(f"环境变量 INVENTORY_PORT='{env_port}' 不是有效端口号，将自动检测")
            selected_port = None
    else:
        selected_port = None

    if selected_port is None:
        try:
            selected_port = find_available_port()
            if selected_port != DEFAULT_PORT:
                logger.info(f"端口 {DEFAULT_PORT} 已被占用，自动切换到 {selected_port}")
            else:
                logger.info(f"使用默认端口 {DEFAULT_PORT}")
        except RuntimeError as e:
            if runtime is not None:
                _show_portable_error(str(e))
                return 1
            logger.error(str(e))
            _write_crash_log(str(e))
            sys.exit(1)

    if runtime is not None and not is_port_available(selected_port):
        _show_portable_error("指定的本地服务端口已被占用；未连接其他账本。")
        return 1

    # ── 2. 后台启动 uvicorn ──
    _clear_startup_failure()
    server_thread = threading.Thread(target=run_backend, args=(selected_port,), daemon=True)
    server_thread.start()

    # ── 3. 等待服务就绪 ──
    try:
        wait_for_server(selected_port, expected_identity=expected_identity)
        logger.info("后端服务已就绪，正在打开应用窗口...")
    except TimeoutError as e:
        reason = _read_startup_failure()
        message = f"{e}；后端已写下失败原因：\n{reason}" if reason else (
            f"{e}\n工作区里没有 startup_error.txt，说明后端不是被启动硬约束拦下的，"
            f"看日志 {os.path.join(os.environ.get('APPDATA', ''), '进销存管理系统', 'app.log')}")
        logger.error(message)
        _write_crash_log(message)
        if runtime is not None:
            _show_portable_error(message)
        _pause_if_console()
        sys.exit(1)
    except (RuntimeError, ValueError) as exc:
        if runtime is None:
            raise
        _show_portable_error(f"无法核对本地服务的账本身份，未打开页面：{exc}")
        return 1

    if runtime is not None:
        try:
            from portable_support import cache_mcp
            mcp_path = cache_mcp(Path(_base), selected_workspace)
            logger.info("单文件版 MCP 程序：%s", mcp_path)
        except Exception as exc:
            logger.warning("未准备独立 MCP 程序，桌面与账本服务仍可用：%s", exc)

    # ── 4. 创建 pywebview 原生窗口 ──
    try:
        import webview
        window = webview.create_window(
            title="进销存管理系统",
            url=f"http://127.0.0.1:{selected_port}",
            width=1280,
            height=800,
            resizable=True,
            fullscreen=False,
            min_size=(1024, 600),
            text_select=True,
        )
        renderer = {}
        if runtime is not None:
            storage = str(selected_workspace / 'webview2')
            os.environ["WEBVIEW2_USER_DATA_FOLDER"] = storage
            renderer = {'gui': 'edgechromium', 'storage_path': storage}
        webview.start(
            debug=os.environ.get('WEBVIEW_DEBUG', '0') == '1',
            private_mode=False,
            **renderer,
        )
    except ImportError as exc:
        if runtime is not None:
            _show_portable_error(f"未能加载内置桌面窗口：{exc}")
            return 1
        logger.warning("pywebview 未安装，切换到浏览器模式...")
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{selected_port}")
    except Exception as e:
        error_detail = f"窗口创建失败: {e}\n\n{traceback.format_exc()}"
        logger.error(error_detail)
        _write_crash_log(error_detail)
        if runtime is not None:
            _show_portable_error(error_detail)
        _pause_if_console()
        sys.exit(1)


if __name__ == "__main__":
    sys.exit(main())

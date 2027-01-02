"""提交前检查（#58）：护栏扫描 + 真相源判据 + git diff --check + Ruff + 密钥/工件扫描。

用法：
    python scripts/pre_commit_check.py              # 有暂存改动查暂存，否则查工作区
    python scripts/pre_commit_check.py --staged     # 只查暂存区（git hook 使用）
    python scripts/pre_commit_check.py --worktree   # 查工作区改动 + 未跟踪文件
    python scripts/pre_commit_check.py --install    # 安装原生 git pre-commit hook
    python scripts/pre_commit_check.py --uninstall  # 移除本脚本安装的 hook

不依赖 pre-commit / husky，不联网。检查内容：
1. 元测试护栏：tests/guard/rules.py 的全部 error 规则对真实目录 0 违规；
2. 真相源判据：backend/lineage 的 TS01~TS07（#155 立 TS01~TS05，#204 加 TS06/TS07）
   + DSL 交叉 + 正则兜底，
   仅在 backend/、扫描器或本脚本被改动时跑（判据要 import 引擎模块，约 2.5 秒）；
3. git diff --check：行尾空白、冲突标记等；
4. Ruff 语义检查（#226）：本次改动的 .py 跑 F821/F811，语法错由 ruff 附带报出，
   补住"看 diff 看不出、启动即死"这一类（并行会话曾把两条语句压成一行，
   只有 py_compile/import 才发现，白烧两轮）；
5. 密钥/工件扫描：私钥、常见 Token、疑似密钥赋值，以及数据库/测试报告/日志等不该入库的文件。

安装 hook 后每次提交约 10–20 秒；`--uninstall` 或删除 `.git/hooks/pre-commit`
即可回退。hook 文件位于 Git 公共 hooks 目录，同一仓库的多个 worktree 共用；
hook 用 `git rev-parse --show-toplevel` 定位**当前提交所在 worktree** 的脚本，
该 worktree 缺少脚本时会明确报错并中止提交，不会静默跳过。
"""
from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
import sys
from datetime import date
from pathlib import Path

# 钩子跑在 Windows 的 GBK 控制台下，lint-imports 的横幅与判定符号（▶ 等）编码不进去，
# 会让检查脚本自己在 print(detail) 处崩溃——判据没跑完就退出，看起来像「检查失败」。
# 输出统一按 UTF-8 且不因个别字符失败：宁可显示成问号，也不能吞掉判定结果。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
# ruff 门禁的实现与合并冒烟共用一份（#227）：两处各写一遍就会两套口径。
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from ruff_gate import in_ruff_scope, run_ruff
from business_dependency_guard import check_backend_dependency_cycles, check_business_dependency_cycles

HOOK_MARKER = "# inventory-system pre-commit check"
MAX_SECRET_SCAN_BYTES = 1_000_000

# 真相源判据的触发范围：判据与扫描器都在 backend/（#204 起扫描器从 tests/ 移进来），
# 本接线自身改动也要复跑。
_TRUTH_SOURCE_SCOPES = (
    "backend/",
    "scripts/pre_commit_check.py",
)

# 分层方向判据（import-linter）的配置、基线与接线；backend/ 改动也要复跑
# （import 图由被改模块决定，任何 backend 源码变化都可能新增/消除违规边）。
_IMPORT_LINTER_CONFIG = ROOT / ".importlinter"
_IMPORT_LINTER_BASELINE = ROOT / ".importlinter_baseline.txt"
_SERVICE_LINTER_CONFIG = ROOT / ".importlinter-services"
_IMPORT_LINTER_SCOPES = (
    "backend/",
    ".importlinter",
    ".importlinter_baseline",
    "scripts/pre_commit_check.py",
)

# 不该进入版本库的运行产物；只拦本次暂存/工作区改动，历史文件不在本脚本清理范围。
_ARTIFACT_PATTERNS = (
    (re.compile(r"(^|/)port\.txt$"), "运行期端口文件"),
    (re.compile(r"(^|/)test[_-]?report\.xml$"), "测试报告 XML"),
    (re.compile(r"(^|/)test[_-].*result.*\.json$"), "测试结果 JSON"),
    (re.compile(r"(^|/).*\.(?:db|sqlite|sqlite3)(?:-(?:journal|wal|shm))?$"), "数据库文件"),
    (re.compile(r"(^|/)(?:test-results|playwright-report[^/]*|htmlcov|\.pytest_cache|__pycache__)/"), "测试产物目录"),
    (re.compile(r"(^|/)\.coverage$"), "覆盖率文件"),
    (re.compile(r"(^|/)(?:frontend/)?test-report\.html$"), "测试报告 HTML"),
    (re.compile(r"(^|/)server\.err$"), "服务错误日志"),
    (re.compile(r".*\.(?:log|pyc|pyo)$"), "日志/字节码文件"),
)

_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"), "私钥块"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS Access Key"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "AWS 临时 Access Key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "GitHub Token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"), "GitHub PAT"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "Slack Token"),
    (re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"), "API Key (sk-)"),
    (
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|client[_-]?secret|private[_-]?key)"
            r"\b\s*[:=]\s*['\"][A-Za-z0-9_\-]{20,}['\"]"
        ),
        "疑似密钥赋值",
    ),
)
_PLACEHOLDER = re.compile(
    r"(?i)(?:example|sample|dummy|fake|changeme|change_me|your[_-]|placeholder|"
    r"x{3,}|\*{3,}|<[^>]*>|\$\{)"
)
_ENV_KEY = re.compile(r"(?i)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIAL)")
# .env 常见写法：KEY=value、export KEY=value（shell 导出）；值两侧引号单独剥离。
_ENV_ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")


class CheckError(RuntimeError):
    """检查无法完成（git 命令失败、文件读不到等）；必须按失败处理，不能当作空结果。"""


def _git(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True)
    except OSError as error:
        raise CheckError(f"无法执行 git：{error}") from error


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _z_paths(*args: str) -> list[str]:
    result = _git(*args)
    if result.returncode != 0:
        detail = _text(result.stderr).strip() or _text(result.stdout).strip() or "无输出"
        raise CheckError(f"git {' '.join(args)} 失败（退出码 {result.returncode}）：{detail}")
    return [_text(item) for item in result.stdout.split(b"\0") if item]


def _staged_paths() -> list[str]:
    return _z_paths("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")


def _worktree_paths() -> list[str]:
    tracked = _z_paths("diff", "--name-only", "--diff-filter=ACMR", "HEAD", "-z")
    untracked = _z_paths("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(set(tracked) | set(untracked))


def _read_snapshot(path: str, staged: bool) -> bytes:
    """读取待检查内容：暂存模式读索引（git show :path），否则读工作区。失败即抛错。"""
    if staged:
        result = _git("show", f":{path}")
        if result.returncode != 0:
            detail = _text(result.stderr).strip() or "无输出"
            raise CheckError(f"无法读取暂存内容 {path}（git show :{path}）：{detail}")
        return result.stdout
    try:
        return (ROOT / path).read_bytes()
    except OSError as error:
        raise CheckError(f"无法读取工作区文件 {path}：{error}") from error


def _artifact_hits(paths: list[str]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for path in paths:
        for pattern, label in _ARTIFACT_PATTERNS:
            if pattern.search(path):
                hits.append((path, label))
                break
    return hits


def _env_secret(line: str) -> bool:
    match = _ENV_ASSIGN.match(line)
    if not match or not _ENV_KEY.search(match.group(1)):
        return False
    value = match.group(2).strip().strip("'\"")
    return len(value) >= 8 and not _PLACEHOLDER.search(value)


def find_secret_issues(path: str, text: str) -> list[tuple[int, str]]:
    """返回 (行号, 类别)；只报类别，不回显密钥值。"""
    issues: list[tuple[int, str]] = []
    is_env = Path(path).name.startswith(".env")
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        for pattern, label in _SECRET_PATTERNS:
            if pattern.search(line) and not _PLACEHOLDER.search(line):
                issues.append((line_no, label))
                break
        else:
            if is_env and _env_secret(line):
                issues.append((line_no, "疑似 .env 密钥值"))
    return issues


def _secret_hits(paths: list[str], staged: bool) -> tuple[list[tuple[str, int, str]], list[tuple[str, str]]]:
    """返回 (命中列表, 未扫描文件列表)；读取失败抛 CheckError，绝不当作通过。"""
    hits: list[tuple[str, int, str]] = []
    unscanned: list[tuple[str, str]] = []
    for path in paths:
        if not staged and not (ROOT / path).is_file():
            # git 的未跟踪列表可能带出目录（如并行 worktree 根）；目录没有可扫描的密钥文本。
            continue
        data = _read_snapshot(path, staged)
        if len(data) > MAX_SECRET_SCAN_BYTES:
            unscanned.append((path, f"超过 {MAX_SECRET_SCAN_BYTES} 字节上限"))
            continue
        if b"\0" in data[:8192]:
            unscanned.append((path, "二进制内容"))
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            unscanned.append((path, "非 UTF-8 文本"))
            continue
        for line_no, label in find_secret_issues(path, text):
            hits.append((path, line_no, label))
    return hits, unscanned


def _staged_guard_sources(paths: list[str]):
    """只读取索引内容做护栏扫描；范围外的文件不读。"""
    from tests.guard import rules

    sources: list[tuple[str, str]] = []
    for path in paths:
        if not rules.is_scoped_path(path):
            continue
        data = _read_snapshot(path, staged=True)
        try:
            sources.append((path, data.decode("utf-8")))
        except UnicodeDecodeError as error:
            raise CheckError(f"无法解码暂存文件 {path}：{error}") from error
    return sources


def check_guard(staged: bool, paths: list[str]) -> tuple[bool, str]:
    try:
        from tests.guard import allowlist, rules
    except Exception as error:  # noqa: BLE001 - 导入失败必须按检查失败处理
        return False, f"无法加载护栏规则：{error}"
    stale_scope = None
    try:
        if staged:
            sources = _staged_guard_sources(paths)
            violations = rules.scan_sources(sources)
            # staged 只扫到部分文件：过期判定只对本次扫描覆盖的路径生效。
            stale_scope = {path for path, _data in sources}
        else:
            violations = rules.scan_repo(ROOT)
    except (CheckError, SyntaxError) as error:
        return False, f"护栏扫描无法完成：{error}"
    kept, stale = allowlist.apply_allowlist(
        violations, allowlist.CLEANUP_ENTRIES, stale_scope=stale_scope)
    # 显式确认合法的形态（REVIEW_ACKNOWLEDGED，#121/#122）先分流——与 test_guard
    # 的真实目录扫描同一语义：仅 review 级可确认，error 级一律阻塞提交（#160）。
    unack, _acked, stale_acked = allowlist.acknowledged(kept, stale_scope=stale_scope)
    # review 级（如 G-30 跨文件同名）不阻塞提交，显示提示交由人工判断。
    review_notes = []
    blocking = []
    for violation in unack:
        severity = rules.RULE_META[violation.rule].severity
        (review_notes if severity == "review" else blocking).append(violation.render())
    details = blocking
    details.extend(
        f"[allowlist] 过期条目：{entry.rule} {entry.path}（违规已消失，请删除）"
        for entry in stale
    )
    details.extend(
        f"[allowlist] 过期确认：{rule} {path}（违规已消失，请删除）"
        for rule, path in stale_acked
    )
    details.extend(f"[review] {note}（不阻塞，人工判断）" for note in review_notes)
    if details:
        if blocking or stale or stale_acked:
            return False, "\n".join(details)
        return True, "\n".join(details)
    return True, f"0 处违规（{len(rules.RULE_META)} 条 error 规则）"


def check_truth_source(paths: list[str]) -> tuple[bool, str]:
    """真相源判据门禁（#155）：TS01~TS07 注册表 + DSL 交叉 + 正则兜底三层。

    判据靠 import 引擎模块读装饰器注册表，只能看工作区文件、拿不到索引快照，
    与护栏扫描的 staged 语义不同；因此只在真相源相关文件被改动时跑一次全量扫描
    （约 2.5 秒），其余提交由 quick 层与合并前冒烟兜底。
    """
    touched = [path for path in paths if path.startswith(_TRUTH_SOURCE_SCOPES)]
    if not touched:
        return True, "未改动真相源相关文件，跳过"
    try:
        import truth_source_scanner as scanner
    except Exception as error:  # noqa: BLE001 - 加载失败必须按检查失败处理
        return False, f"无法加载真相源扫描器：{error}"
    try:
        violations = scanner.scan()
    except Exception as error:  # noqa: BLE001 - 扫描异常必须按检查失败处理
        return False, f"真相源扫描无法完成：{error}"
    if not scanner.registry_loaded():
        # 空注册表会让判据一律返回「无违规」，等于门禁没上膛，不能当通过。
        return False, "装饰器注册表为空：引擎模块未导入成功，真相源判据形同失效"

    blocking = scanner.error_violations(violations)
    advisory = [v for v in violations if v["severity"] != "ERROR"]
    if blocking:
        return False, scanner.render_violations(blocking)
    if advisory:
        return True, "\n".join(
            f"[{v['severity']}] {v['rule_id']} {v['message']}（不阻塞，人工判断）"
            for v in advisory
        )
    return True, f"0 处 ERROR 违规（TS01~TS07 + DSL 交叉 + 正则兜底，相关改动 {len(touched)} 个文件）"


def _layer_member_names() -> set[str] | None:
    """解析 .importlinter 全部 layers 成员名；解析失败返回 None（配置被改坏时由 lint-imports 报）。"""
    try:
        text = _IMPORT_LINTER_CONFIG.read_text(encoding="utf-8")
    except OSError:
        return None
    in_layers = False
    members: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_layers = False
            continue
        if stripped == "layers =":
            in_layers = True
            continue
        if in_layers:
            if not stripped:
                in_layers = False
                continue
            if stripped.startswith("#") or ("=" in stripped and not any(
                separator in stripped for separator in (":", "|")
            )):
                # 段内其他键值行（如 exhaustive）不是层成员
                continue
            # 一行一层；行内用单一分隔符（冒号或管道）连接多个成员
            sep = ":" if ":" in stripped else "|"
            members.update(name.strip() for name in stripped.split(sep))
    return members


def check_layer_registration() -> tuple[bool, str]:
    """新模块必须登记（等效 import-linter exhaustive：无公共父容器时 exhaustive 不可用，
    由本判据补位）。backend/ 顶层成员（真包与单文件模块）必须出现在 .importlinter 层清单。
    """
    if not _IMPORT_LINTER_CONFIG.exists():
        # 合成测试仓库没有 .importlinter；真实仓库配置被删时由 check_import_linter 红。
        return True, "无 .importlinter（合成环境），跳过登记判据"
    members = _layer_member_names()
    if members is None:
        return False, "无法解析 .importlinter 的 layers 清单，登记判据失效"

    unregistered: list[str] = []
    for entry in sorted(BACKEND.iterdir()):
        if entry.name == "__init__.py":
            continue
        if entry.is_dir():
            if (entry / "__init__.py").exists():
                if f"backend.{entry.name}" not in members:
                    unregistered.append(f"backend.{entry.name}/（包）")
                continue
            # namespace 目录：含 .py 才参与 import 图，按顶级名登记
            py_files = list(entry.glob("*.py"))
            if py_files and entry.name not in members:
                unregistered.append(f"{entry.name}/（namespace 包，{len(py_files)} 个模块）")
            continue
        if entry.suffix == ".py":
            if f"backend.{entry.stem}" not in members:
                unregistered.append(f"backend/{entry.name}")
    if unregistered:
        return False, (
            "以下 backend/ 顶层成员未登记进 .importlinter 分层清单（新模块必须登记，"
            "backend.* 与顶级名两套节点放同一层）：\n" + "\n".join(f"  {name}" for name in unregistered)
        )
    return True, f"backend/ 顶层成员已全部登记（{len(members)} 个层成员名）"


def _run_lint_imports(config=None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    # services 等为 namespace 包。继承另一份检出的 PYTHONPATH 会混入同名模块，
    # 甚至让被测工作树的违规导入被另一份源码遮住。只扫描本工作树。
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT), str(BACKEND)))
    # import-linter 读配置与源码用子进程的默认编码（Windows 上是 ANSI 代码页 cp936/cp1252），
    # 而 .importlinter 与 backend 源码一律 UTF-8 含中文；不强制 UTF-8 模式会在读配置时
    # UnicodeDecodeError 崩溃，判据拿不到结果。仓库文件编码是唯一事实，与本机 locale 无关。
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        ["lint-imports", "--config", str(config or _IMPORT_LINTER_CONFIG)],
        cwd=str(ROOT), capture_output=True, env=env,
    )


_IMPORT_VIOLATION_RE = re.compile(r"^-\s+(.+?)\s+->\s+(.+?)\s+\(l\.([\d, l\.]+)\)\s*$")


def _parse_lint_violations(output: str) -> list[tuple[str, str, str]]:
    """从 lint-imports 输出解析违规行 [(源, 目标, 行号)]。

    条目以 "- " 开头、以 ")" 收口；控制台宽度会把长条目折行（多行号列表最常见），
    逐行解析会静默漏掉整条违规——先按条目聚合再匹配。行号组是 "l.N, l.M, ..."
    重复模式，落库前归一成 "N, M, ..."。

    不解析契约归属：两类契约的违规对（forbidden 只拦 routers->引擎，layers 不拦该方向）
    实测不重叠，(源, 目标) 二元组即可与基线条目一一对应。
    """
    violations: list[tuple[str, str, str]] = []
    buffer = ""

    def _flush() -> None:
        nonlocal buffer
        if buffer:
            match = _IMPORT_VIOLATION_RE.match(buffer.strip())
            if match:
                violations.append((
                    match.group(1), match.group(2),
                    match.group(3).replace("l.", "").strip(),
                ))
        buffer = ""

    for raw in output.splitlines():
        line = raw.rstrip()
        if line.startswith("- "):
            _flush()
            buffer = line
        elif buffer and line.strip() and not line.strip().endswith(":"):
            # 条目延续行（折行）；小节标题以 ":" 结尾，不并入
            buffer += " " + line.strip()
        if buffer.endswith(")"):
            _flush()
    _flush()
    return violations


def _parse_baseline() -> tuple[dict[tuple[str, str], dict], list[str]]:
    """读取基线条目。返回 (条目 dict keyed (源, 目标), 解析失败行)。"""
    entries: dict[tuple[str, str], dict] = {}
    bad: list[str] = []
    if not _IMPORT_LINTER_BASELINE.exists():
        return entries, bad
    for line_no, line in enumerate(_IMPORT_LINTER_BASELINE.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = [part.strip() for part in stripped.split("|")]
        if len(parts) != 6:
            bad.append(f"第 {line_no} 行字段数不是 6：{stripped}")
            continue
        # 6 字段：契约 | 源 -> 目标 | 行号 | reason | doc_ref | expires
        contract = parts[0]
        raw_pair = parts[1]
        if "->" not in raw_pair:
            bad.append(f"第 {line_no} 行缺少 '源 -> 目标'：{raw_pair}")
            continue
        src, dst = (segment.strip() for segment in raw_pair.split("->", 1))
        entries[(src, dst)] = {
            "lines": parts[2], "reason": parts[3], "doc_ref": parts[4], "expires": parts[5],
            "line_no": line_no,
        }
    return entries, bad


def check_backend_business_boundaries(paths: list[str]) -> tuple[bool, str]:
    if not any(path.startswith(("backend/", "scripts/business_dependency_guard.py",
                                "scripts/pre_commit_check.py")) for path in paths):
        return True, "本次未改动后端业务边界"
    return check_backend_dependency_cycles(BACKEND)


def check_command_business_boundaries(paths: list[str]) -> tuple[bool, str]:
    """业务命令与效果声明不能相互调用；共同事实应下沉服务层。"""
    if not any(path.startswith(("backend/commands/", "scripts/business_dependency_guard.py",
                                "scripts/pre_commit_check.py")) for path in paths):
        return True, "本次未改动命令边界"
    return check_business_dependency_cycles(BACKEND / "commands")


def check_service_boundaries(paths: list[str]) -> tuple[bool, str]:
    """服务包独立扫描，禁止反向入口依赖和服务循环；不沿用旧分层豁免。"""
    if not any(path.startswith(_IMPORT_LINTER_SCOPES) for path in paths):
        return True, "本次未改动服务边界相关文件"
    if not _SERVICE_LINTER_CONFIG.exists():
        if (BACKEND / "services").exists() or _IMPORT_LINTER_CONFIG.exists():
            return False, "服务边界配置 .importlinter-services 缺失"
        return True, "合成仓库无服务边界配置"
    try:
        result = _run_lint_imports(_SERVICE_LINTER_CONFIG)
    except OSError as error:
        return False, f"无法启动服务边界检查：{error}"
    output = _text(result.stdout) + _text(result.stderr)
    if result.returncode:
        return False, "服务边界检查失败：\n" + "\n".join(output.splitlines()[-35:])
    return True, "服务依赖方向及无环检查通过"


def check_import_linter(paths: list[str]) -> tuple[bool, str]:
    """分层方向判据（import-linter 双契约）+ 基线棘轮。

    只在分层判据相关文件被改动时跑一次全量（数秒），其余提交由合并前冒烟兜底。
    基线棘轮三条规则（与 T2 冻结清单同纪律）：基线只能变短；每条必须有
    reason + doc_ref + expires；本判据不允许为消红加条目，新增违规必须修复代码。
    """
    touched = [path for path in paths if path.startswith(_IMPORT_LINTER_SCOPES)]
    if not _IMPORT_LINTER_CONFIG.exists():
        # 合成测试仓库（tests/guard/test_pre_commit_check.py）没有 .importlinter 也没有
        # backend/：不相关提交照常通过。但相关文件被改动而配置缺失 = 配置被删或未创建，
        # 判据失效必须红，不能静默放行。
        if touched:
            return False, ".importlinter 不存在，但分层判据相关文件被改动（配置被删除或未创建，判据失效）"
        return True, "无 .importlinter（合成环境），跳过分层判据"
    registration_ok, registration_detail = check_layer_registration()
    if not touched:
        return registration_ok, registration_detail
    try:
        result = _run_lint_imports()
    except OSError as error:
        return False, f"无法启动 lint-imports（是否已安装 import-linter？）：{error}"
    output = _text(result.stdout) + _text(result.stderr)
    violations = _parse_lint_violations(_text(result.stdout))

    if result.returncode != 0 and not violations:
        return False, (
            "lint-imports 无法完成判定（退出码 {code}）：\n{tail}".format(
                code=result.returncode, tail="\n".join(output.splitlines()[-15:])
            )
        )

    baseline, bad_lines = _parse_baseline()
    details: list[str] = []
    ok = registration_ok and not bad_lines
    if not registration_ok:
        details.append(registration_detail)

    if bad_lines:
        details.extend(f"[基线格式] {line}" for line in bad_lines)

    # 过期条目
    today = date.today()
    for key, entry in baseline.items():
        try:
            expired = date.fromisoformat(entry["expires"]) < today
        except ValueError:
            expired = True
            details.append(
                f"[基线过期] 第 {entry['line_no']} 行 expires 不是 ISO 日期：{entry['expires']}"
            )
            ok = False
            continue
        if expired:
            details.append(
                f"[基线过期] {key[0]} -> {key[1]}（expires {entry['expires']}）：处置或续期"
            )
            ok = False

    # 新增违规：不在基线 → 红（只能修复，不许加条目）
    new_violations = [v for v in violations if (v[0], v[1]) not in baseline]
    for src, dst, lines in new_violations:
        details.append(f"[新增违规] {src} -> {dst}（l.{lines}）——修复代码，不许加基线条目")
    if new_violations:
        ok = False

    # 已修好的条目：提示删除（基线只能变短）
    violated_keys = {(v[0], v[1]) for v in violations}
    for key, entry in baseline.items():
        if key not in violated_keys:
            details.append(
                f"[基线可清理] 第 {entry['line_no']} 行（{key[0]} -> {key[1]}）：违规已消失，请删除该条目"
            )

    if details:
        return ok, "\n".join(details)
    kept = len(violations)
    return registration_ok, (
        f"分层方向判据通过（lint-imports 全量：{kept} 条违规全部在基线内；登记判据："
        f"{registration_detail}）"
    )


def check_diff(staged: bool) -> tuple[bool, str]:
    commands = [["diff", "--cached", "--check"]]
    if not staged:
        commands.append(["diff", "--check"])
    output: list[str] = []
    ok = True
    for args in commands:
        result = _git(*args)
        text = _text(result.stdout + result.stderr).strip()
        if result.returncode != 0:
            ok = False
            output.append(text or f"git {' '.join(args)} 退出码 {result.returncode}")
    return ok, "\n".join(output)


def check_ruff(paths: list[str], staged: bool) -> tuple[bool, str]:
    """本次改动的 Python 必须能解析，且没有未定义或被遮蔽的名字（实现见 ruff_gate）。"""
    targets = [path for path in paths if in_ruff_scope(path)]
    if not targets:
        return True, ""
    try:
        contents = {path: _read_snapshot(path, staged) for path in targets}
    except CheckError as error:
        return False, str(error)
    return run_ruff(contents, ROOT / "ruff.toml")


def _hooks_dir() -> Path:
    result = _git("rev-parse", "--git-path", "hooks")
    raw = _text(result.stdout).strip()
    if result.returncode != 0 or not raw:
        raise RuntimeError("无法定位 Git hooks 目录，请确认当前目录是 Git 仓库")
    path = Path(raw)
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    return path


def install_hook() -> int:
    hook = _hooks_dir() / "pre-commit"
    if hook.exists():
        existing = _text(hook.read_bytes())
        if HOOK_MARKER not in existing:
            print(f"已有非本脚本安装的 pre-commit hook，拒绝覆盖：{hook}")
            return 1
    content = (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        "# 卸载：在任意包含本脚本的 worktree 运行 python scripts/pre_commit_check.py --uninstall\n"
        'root=$(git rev-parse --show-toplevel) || { echo "pre-commit: 无法定位当前 worktree 根目录，提交中止。" >&2; exit 1; }\n'
        'script="$root/scripts/pre_commit_check.py"\n'
        'if [ ! -f "$script" ]; then\n'
        '  echo "pre-commit: 当前 worktree 缺少 scripts/pre_commit_check.py，无法执行提交前检查。" >&2\n'
        '  echo "pre-commit: 请在包含该脚本的 worktree 提交，或在任一 worktree 运行 --uninstall 移除共享 hook。" >&2\n'
        "  exit 1\n"
        "fi\n"
        'exec python "$script" --staged\n'
    )
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(content, encoding="utf-8", newline="\n")
    try:
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    print(f"已安装 pre-commit hook：{hook}")
    print("回退：python scripts/pre_commit_check.py --uninstall")
    return 0


def uninstall_hook() -> int:
    hook = _hooks_dir() / "pre-commit"
    if not hook.exists():
        print(f"未安装 pre-commit hook：{hook}")
        return 0
    if HOOK_MARKER not in _text(hook.read_bytes()):
        print(f"现有 hook 不是本脚本安装的，拒绝删除：{hook}")
        return 1
    hook.unlink()
    print(f"已移除 pre-commit hook：{hook}")
    return 0


def run_checks(staged: bool) -> int:
    try:
        paths = _staged_paths() if staged else _worktree_paths()
    except CheckError as error:
        print(f"== 提交前检查失败 ==\n无法枚举待检查文件：{error}")
        return 1
    mode = "暂存区" if staged else "工作区改动 + 未跟踪文件"
    print(f"== 提交前检查（{mode}，{len(paths)} 个文件）==")

    failures = 0
    ok, detail = check_guard(staged, paths)
    print(f"\n[护栏扫描] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_truth_source(paths)
    print(f"\n[真相源判据] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_layer_registration()
    print(f"\n[分层登记] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_import_linter(paths)
    print(f"\n[分层方向判据] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_backend_business_boundaries(paths)
    print(f"\n[后端分层无环] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_command_business_boundaries(paths)
    print(f"\n[命令业务边界] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_service_boundaries(paths)
    print(f"\n[服务业务边界] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_diff(staged)
    print(f"\n[git diff --check] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    ok, detail = check_ruff(paths, staged)
    print(f"\n[Ruff 语义检查] {'通过' if ok else '失败'}")
    if detail:
        print(detail)
    failures += 0 if ok else 1

    artifact_hits = _artifact_hits(paths)
    print(f"\n[工件扫描] {'通过' if not artifact_hits else '失败'}")
    for path, label in artifact_hits:
        print(f"  {path}：{label}（运行产物不应入库）")
    failures += 0 if not artifact_hits else 1

    try:
        secret_hits, unscanned = _secret_hits(paths, staged)
    except CheckError as error:
        print(f"\n[密钥扫描] 失败：{error}")
        failures += 1
    else:
        status = "失败" if secret_hits else ("通过（有未扫描项）" if unscanned else "通过")
        print(f"\n[密钥扫描] {status}")
        for path, line_no, label in secret_hits:
            print(f"  {path}:{line_no}：{label}")
        if unscanned:
            print(f"  警告：{len(unscanned)} 个文件未扫描，内容未经密钥检查：")
            for path, reason in unscanned:
                print(f"    {path}：{reason}")
        failures += 0 if not secret_hits else 1

    if failures:
        print(f"\n检查未通过：{failures} 项失败。修复后重跑，或用 --uninstall 回退 hook。")
        return 1
    print("\n全部通过。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="提交前检查：护栏扫描 + git diff --check + Ruff + 密钥/工件扫描")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="只检查暂存区（git hook 使用）")
    mode.add_argument("--worktree", action="store_true", help="检查工作区改动 + 未跟踪文件")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true", help="安装原生 git pre-commit hook")
    action.add_argument("--uninstall", action="store_true", help="移除本脚本安装的 hook")
    options = parser.parse_args()

    if options.install:
        try:
            return install_hook()
        except RuntimeError as error:
            print(error)
            return 1
    if options.uninstall:
        try:
            return uninstall_hook()
        except RuntimeError as error:
            print(error)
            return 1

    staged = options.staged
    if not options.staged and not options.worktree:
        try:
            staged = bool(_staged_paths())
        except CheckError as error:
            print(f"无法读取暂存区：{error}")
            return 1
        if not staged:
            print("提示：暂存区为空，改为检查工作区改动。")
    return run_checks(staged)


if __name__ == "__main__":
    sys.exit(main())

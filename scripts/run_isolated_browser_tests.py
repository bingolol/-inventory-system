"""自建测试工作区和独占服务，再运行浏览器测试；不复用业务服务。"""

import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_support.runtime import OwnedTestWorkspace
from backend.instance_identity import build_identity, require_matching_identity

# 与 backend/main.py 的 KEEP_ALIVE_TIMEOUT_SECONDS 同一口径（本脚本不起 ASGI app，
# 不便 import 那个模块，所以同名再声明一次）。两处取值不得漂，由
# tests/unit/test_server_keep_alive.py 扫全部启动入口双向钉住。
# 不设这项时 uvicorn 落默认 5 秒，spec 里一段 UI 操作把池化连接晾过 5 秒，
# 下一次 page.request 就吃 socket hang up（#236 / #74 条 7 的 CI 偶发根因）。
KEEP_ALIVE_TIMEOUT_SECONDS = 75

# e2e 模块划分：按业务域分组、按依赖顺序执行，覆盖 frontend/tests/e2e 全部可运行 spec。
# 逐模块调用 playwright（同一套隔离服务只启动一次），每个模块结束立刻打印结果，
# 中断只损失未跑模块；传域名（中文或 DOMAIN_ALIASES 里的短名，如 `tax`）可单独跑一个域。
# 过滤词按绝对路径正则匹配：必须带 .spec 后缀，否则会撞仓库根目录名 inventory-system
# （'inventory' 一词匹配所有文件路径，实测退化为跑全量）；'intake' 是有意的宽匹配（三个收件 spec）。
E2E_MODULES = [
    ('基础数据', ['products.spec', 'inventory.spec', 'suppliers.spec', 'customers.spec']),
    ('业务单据', ['purchases.spec', 'sales.spec', 'sale-edit.spec', 'invoices.spec',
                  'desktop-invoice-expense-decisions.spec', 'desktop-order-decision-density.spec',
                  'no-invoice-recovery.spec', 'no-invoice-persistent-restart.spec']),
    ('资金费用', ['expenses.spec', 'cashflow.spec', 'bank-transactions.spec',
                  'bank-reconciliation-read-states.spec', 'bank-authority-readback.spec', 'w4-named-confirmation.spec',
                  'audit-business-correctness.spec']),
    ('收件流程', ['intake']),
    ('账簿报表', ['reports.spec', 'financial-reports.spec', 'report-template.spec', 'report-filling.spec',
                  'report-evidence.spec', 'report-versions.spec',
                  'reconciliations.spec', 'logs.spec', 'knowledge.spec', 'project-cost.spec',
                  'integration-acceptance-486.spec',
                  'desktop-balance-sheet-trace.spec', 'desktop-opening-review.spec', 'journal-amount-read.spec',
                  'journal-move-type-labels.spec',
                  'desktop-linked-dialogs.spec', 'authority-reconcile-opening-lifecycle.spec']),
    ('税务', ['tax-report.spec', 'tax-check.spec', 'tax-payment.spec', 'tax-evidence.spec',
              'desktop-tax-and-settings-guidance.spec']),
    # 跨业务的桌面入口、子流程和弹窗矩阵集中巡检；收件专项仍由上面的 intake 前缀收录。
    ('系统巡检', ['dashboard.spec', 'business-todos.spec', 'navigation.spec', 'personal.spec',
                  'backup.spec', 'admin-permission.spec', 'isolation.spec', 'accountingGuide.spec',
                  'consoleErrors.spec', 'account-identity.spec', 'backup-authorized-download.spec', 'ledger-late-response.spec',
                  'desktop-workbench-two-states.spec', 'desktop-entry-visual-matrix.spec',
                  'desktop-component-guidance.spec', 'desktop-density-guidance.spec',
                  'desktop-detail-retention.spec', 'desktop-nested-confirmation-guidance.spec',
                  'desktop-nested-review-layout.spec', 'desktop-second-level.spec',
                  'desktop-subflow-guidance.spec', 'desktop-user-decision-density.spec']),
    ('巧游回放', ['qiaoyou-full-replay.spec']),
]

# 域短名：npm 脚本和手敲命令走 cmd，中文参数有编码风险，一律用 ASCII 别名传给本脚本。
DOMAIN_ALIASES = {
    'base': '基础数据', 'bills': '业务单据', 'funds': '资金费用', 'intake': '收件流程',
    'books': '账簿报表', 'tax': '税务', 'system': '系统巡检', 'qiaoyou': '巧游回放',
}


def reserve_port():
    with socket.socket() as connection:
        connection.bind(('127.0.0.1', 0))
        return connection.getsockname()[1]


def request_json(url, *, data=None, headers=None):
    payload = json.dumps(data).encode() if data is not None else None
    request = Request(url, data=payload, headers={"Content-Type": "application/json", **(headers or {})})
    with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
        return json.load(response)


def wait_for_identity(process, endpoint, manifest, log):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('测试服务启动失败，进程已退出。原始日志：\n' + log.read_text(encoding='utf-8', errors='replace')[-4000:])
        try:
            payload = request_json(endpoint + '/api/health')
        except (URLError, TimeoutError, ConnectionError):
            time.sleep(0.2)
            continue
        require_matching_identity(manifest['identity'], payload)
        if payload.get('test_run_id') != manifest['run_id']:
            raise RuntimeError('服务不是本次自建测试实例，拒绝登录和写入。')
        return
    raise RuntimeError('等待独立测试服务超时，未执行登录或业务写入。')


def start_child(arguments, cwd, environment, log):
    with log.open('wb') as output:
        return subprocess.Popen(arguments, cwd=cwd, env=environment, stdout=output, stderr=output,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def stop_child(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        try:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)],
                           capture_output=True, timeout=10, check=False)
        except subprocess.TimeoutExpired:
            # Only this runner's child handle may be terminated below.
            pass
    else:
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description='自建隔离环境的浏览器测试入口')
    parser.add_argument('--keep', action='store_true', help='保留临时日志及测试结果')
    parser.add_argument('--fail-fast', action='store_true', help='模块失败后停止后续模块（默认继续跑完拿全貌）')
    parser.add_argument('--parallel', type=int, default=1, help='模块级并行度：每个模块独立隔离环境并发执行（仅无参数全量模式生效）')
    parser.add_argument('tests', nargs='*', help='spec 名或域名（中文或短名，如 tax）；不传则按域顺序跑全量')
    options, extra = parser.parse_known_args()
    options.tests = [DOMAIN_ALIASES.get(name, name) for name in options.tests]

    # 域名一次只能传一个：多个域名会被 playwright 当成 spec 过滤，报 No tests found。
    module_map = dict(E2E_MODULES)
    module_args = [name for name in options.tests if name in module_map]
    if len(options.tests) > 1 and module_args:
        parser.error(
            '一次只能指定一个域名，多个域请分开运行；域名也不能与 spec 名混用。'
            f'收到：{"、".join(options.tests)}。'
            '用法：python scripts/run_isolated_browser_tests.py tax（或 税务）；'
            '也可直接传 spec 名（可多个）：python scripts/run_isolated_browser_tests.py tax-report.spec consoleErrors.spec。'
            f'可选域名：{"、".join(DOMAIN_ALIASES)}。'
        )

    # 模块级并行：把每个模块作为独立子进程（各自全套隔离环境）并发执行，
    # 从根上绕开"共享单一后端导致 workers>1 假失败"的限制；输出带 [模块名] 前缀实时流式。
    if not options.tests and options.parallel and options.parallel > 1:
        import concurrent.futures

        def run_module(module_name):
            prefix = f'[{module_name}] '
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), module_name],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace',
            )
            for line in proc.stdout:
                print(prefix + line, end='', flush=True)
            return module_name, proc.wait()

        print(f'==== 模块级并行 ×{options.parallel}，共 {len(E2E_MODULES)} 个模块，各自独立隔离环境 ====', flush=True)
        parallel_start = time.monotonic()
        failed_modules = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=options.parallel) as pool:
            for module_name, code in pool.map(run_module, [name for name, _ in E2E_MODULES]):
                status = '通过' if code == 0 else f'失败（退出码 {code}）'
                print(f'◀ 模块 {module_name}: {status}', flush=True)
                if code != 0:
                    failed_modules.append(module_name)
        total = (time.monotonic() - parallel_start) / 60
        if failed_modules:
            print(f'\n==== 完成（{total:.1f} 分钟）：{len(failed_modules)} 个模块失败：{"、".join(failed_modules)} ====', flush=True)
            return 1
        print(f'\n==== 全部模块通过（{total:.1f} 分钟） ====', flush=True)
        return 0
    runtime = OwnedTestWorkspace()
    print('独立测试工作区：' + str(runtime.root), flush=True)
    processes = []
    success = False
    try:
        environment = runtime.environment()
        environment['INVENTORY_TEST_PYTHON'] = sys.executable
        backend_port = reserve_port()
        frontend_port = reserve_port()
        while frontend_port == backend_port:
            frontend_port = reserve_port()
        manifest = {
            'version': 1, 'run_id': runtime.run_id, 'workspace': str(runtime.root),
            'identity': build_identity(ROOT, runtime.root),
            'backend_url': f'http://127.0.0.1:{backend_port}',
            'frontend_url': f'http://127.0.0.1:{frontend_port}',
            'auth_state': str(runtime.root / 'auth' / 'state.json'),
            'output_dir': str(runtime.root / 'playwright-results'),
            'username': 'test-' + runtime.run_id[:12], 'password': secrets.token_urlsafe(24),
        }
        manifest_file = runtime.root / 'browser-runtime.json'
        manifest_file.write_text(json.dumps(manifest), encoding='utf-8')
        environment['INVENTORY_E2E_MANIFEST'] = str(manifest_file)
        environment['E2E_BACKEND_URL'] = manifest['backend_url']
        backend_log = runtime.root / 'backend-process.log'
        backend = start_child([
            sys.executable, '-m', 'uvicorn', 'main:app',
            '--host', '127.0.0.1', '--port', str(backend_port),
            '--timeout-keep-alive', str(KEEP_ALIVE_TIMEOUT_SECONDS),
        ], ROOT / 'backend', environment, backend_log)
        processes.append(backend)
        wait_for_identity(backend, manifest['backend_url'], manifest, backend_log)
        identity_headers = {'X-Instance-ID': manifest['identity']['instance_id'], 'X-Operator': 'user'}
        # 先注册首个管理员（会建默认账本），认证启用后建账本才有合法身份；
        # 再带着令牌建两个业务账本，浏览器用例按名字选账本。
        registered = request_json(manifest['backend_url'] + '/api/auth/register', data={
            'username': manifest['username'], 'password': manifest['password'],
            'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
        }, headers=identity_headers)
        headers = {**identity_headers, 'Authorization': 'Bearer ' + registered['access_token']}
        for kind in ('company', 'personal'):
            account = request_json(manifest['backend_url'] + '/api/accounts', data={
                'name': '隔离测试' + ('公司' if kind == 'company' else '个人'),
                'type': kind, 'code': kind + '-' + runtime.run_id,
                'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city',
            }, headers=headers)
            prefix = '' if kind == 'company' else 'personal_'
            manifest[prefix + 'account_id'] = account['id']
            manifest[prefix + 'ledger_uid'] = account['ledger_uid']
        manifest_file.write_text(json.dumps(manifest), encoding='utf-8')
        agent = subprocess.run([sys.executable, '-c', '''
import json, os
from mcp_server import tools
from mcp_server.server import _init_database
from database import SessionLocal
from models import AuditLog
manifest = json.load(open(os.environ['INVENTORY_E2E_MANIFEST'], encoding='utf-8'))
# Match the real stdio entry point: audit listeners are process-local, even
# if the HTTP service has already initialized this same isolated database.
_init_database()
assert tools.get_connection_context({})['identity'] == manifest['identity']
tools.set_current_account({'account_id': manifest['account_id'], 'instance_id': manifest['identity']['instance_id'],
                           'ledger_uid': manifest['ledger_uid']})
tools.setup_basic_data({'products': [
    {'name': '助手隔离样例', 'sku': 'ISOLATION-AGENT', 'category': '商品', 'unit': '个',
     'track_inventory': True}]})
products = [p for p in tools.list_products({})['products'] if p['sku'] == 'ISOLATION-AGENT']
assert len(products) == 1, '独立助手样品必须恰好一件'
with SessionLocal() as db:
    snapshots = db.query(AuditLog).filter_by(account_id=manifest['account_id'], entity_type='products',
        entity_id=products[0]['id'], action='create').all()
    assert len(snapshots) == 1 and snapshots[0].operator == 'ai', '独立助手必须留下同账唯一真实创建快照'

'''], cwd=ROOT, env={**environment, 'PYTHONPATH': str(ROOT / 'backend'),
            # Only this assistant subprocess receives the real isolated administrator access token.
            # Never persist it in the shared manifest or inheritable environment.
            'INVENTORY_MCP_ACCESS_TOKEN': registered['access_token']},
            capture_output=True, text=True, encoding='utf-8')
        (runtime.root / 'agent-process.log').write_text(agent.stdout + agent.stderr, encoding='utf-8')
        if agent.returncode:
            raise RuntimeError('独立助手测试失败，请查看临时工作区的助手日志。')
        frontend_log = runtime.root / 'frontend-process.log'
        # 预构建 + preview：比 dev 服务器省去每个页面的按需编译，页面加载显著提速
        dist_dir = str(runtime.root / 'frontend-dist')
        build = subprocess.run(['node', 'node_modules/vite/bin/vite.js', 'build', '--outDir', dist_dir, '--emptyOutDir'], cwd=ROOT / 'frontend', env=environment)
        if build.returncode:
            raise RuntimeError('前端预构建失败（详见上方 vite build 输出），未执行浏览器测试。')
        frontend = start_child(['node', 'node_modules/vite/bin/vite.js', 'preview', '--host', '127.0.0.1', '--port', str(frontend_port), '--strictPort', '--outDir', dist_dir], ROOT / 'frontend', environment, frontend_log)
        processes.append(frontend)
        wait_for_identity(frontend, manifest['frontend_url'], manifest, frontend_log)
        # 参数解析：模块名展开为该模块 spec；多个 spec 直传；无参数按模块顺序全量
        if options.tests and len(options.tests) == 1 and options.tests[0] in module_map:
            plan = [(options.tests[0], module_map[options.tests[0]])]
        elif options.tests:
            plan = [('指定用例', list(options.tests))]
        else:
            plan = E2E_MODULES

        def run_specs(specs):
            # 多位置参数为 OR 过滤（税务模块实测可用）；过滤词必须在 E2E_MODULES 中带 .spec 后缀防撞根目录名
            spec_env = dict(environment)
            if any('qiaoyou' in spec for spec in specs):
                spec_env['PLAYWRIGHT_QIAYOU'] = '1'
            return subprocess.run(['node', 'node_modules/@playwright/test/cli.js', 'test', *specs, *extra], cwd=ROOT / 'frontend', env=spec_env).returncode

        if len(plan) == 1 and plan[0][0] == '指定用例':
            code = run_specs(plan[0][1])
            success = code == 0
            return code

        failed_modules = []
        started = time.monotonic()
        for idx, (name, specs) in enumerate(plan, 1):
            print(f'\n▶ 模块 {idx}/{len(plan)} {name}（{", ".join(specs)}）', flush=True)
            module_start = time.monotonic()
            code = run_specs(specs)
            elapsed = (time.monotonic() - module_start) / 60
            if code == 0:
                print(f'◀ 模块 {idx}/{len(plan)} {name}: 通过，用时 {elapsed:.1f} 分钟', flush=True)
            else:
                failed_modules.append(name)
                print(f'◀ 模块 {idx}/{len(plan)} {name}: 失败（退出码 {code}），用时 {elapsed:.1f} 分钟', flush=True)
                if options.fail_fast:
                    print('fail-fast：停止后续模块', flush=True)
                    break
        total = (time.monotonic() - started) / 60
        if failed_modules:
            print(f'\n==== 完成（{total:.1f} 分钟）：{len(failed_modules)} 个模块失败：{"、".join(failed_modules)} ====', flush=True)
            success = False
            return 1
        print(f'\n==== 全部模块通过（{total:.1f} 分钟） ====', flush=True)
        success = True
        return 0
    finally:
        stop_errors = []
        for process in reversed(processes):
            try:
                stop_child(process)
            except (OSError, subprocess.TimeoutExpired) as error:
                stop_errors.append(f'{process.pid}: {error}')
        if success and not options.keep and not stop_errors:
            runtime.close()
        else:
            print('临时测试资料保留于：' + str(runtime.root), flush=True)
        if stop_errors:
            raise RuntimeError('独立测试子进程未能确认退出：' + '；'.join(stop_errors))


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())

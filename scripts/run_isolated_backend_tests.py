"""分进程运行历史测试组，隔离收集阶段绑定的数据库会话与应用全局状态。"""

import argparse
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_support.runtime import OwnedTestWorkspace

GROUPS = ('unit', 'invariants', 'golden', 'integration', 'transaction', 'e2e', 'isolation', 'launcher')


def main():
    parser = argparse.ArgumentParser(description='按测试组隔离进程的后端测试入口')
    parser.add_argument('groups', nargs='*', help='不指定时运行全部测试组')
    parser.add_argument('--keep', action='store_true', help='保留临时测试日志')
    options = parser.parse_args()
    if any(group not in GROUPS for group in options.groups):
        parser.error('未知测试组，可选项：' + ', '.join(GROUPS))
    runtime = OwnedTestWorkspace()
    failures = []
    completed = False
    try:
        for group in options.groups or GROUPS:
            command = ([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests/launcher', '-v'] if group == 'launcher'
                       else [sys.executable, '-m', 'pytest', f'tests/{group}', '-q', '--maxfail=5'])
            logfile = runtime.root / (group + '.log')
            with logfile.open('wb') as output:
                result = subprocess.run(command, cwd=ROOT, env=runtime.environment(), stdout=output, stderr=subprocess.STDOUT)
            text = logfile.read_text(encoding='utf-8', errors='replace')
            print(f'测试组 {group}：' + ('通过' if result.returncode == 0 else '失败'), flush=True)
            print('\n'.join(text.splitlines()[-14:]), flush=True)
            if result.returncode:
                failures.append(group)
        completed = True
        return 1 if failures else 0
    finally:
        if not completed or failures or options.keep:
            print('测试日志保留于：' + str(runtime.root), flush=True)
        else:
            runtime.close()


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())

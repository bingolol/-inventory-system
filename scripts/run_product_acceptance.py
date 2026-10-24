"""完整虚构案例的可复验入口，保留隔离日志及逐项证据。"""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_support.runtime import OwnedTestWorkspace


def main():
    runtime = OwnedTestWorkspace()
    environment = {**runtime.environment(), 'INVENTORY_ACCEPTANCE_EVIDENCE': str(runtime.root / 'acceptance-evidence')}
    logfile = runtime.root / 'product-acceptance.log'
    with logfile.open('wb') as stream:
        result = subprocess.run([sys.executable, '-m', 'pytest', 'tests/integration/test_product_acceptance.py',
            '-q', '-s', '--tb=short'], cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT)
    print('\n'.join(logfile.read_text(encoding='utf-8', errors='replace').splitlines()[-18:]))
    print('完整案例日志及证据保留于：' + str(runtime.root))
    return result.returncode


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(main())

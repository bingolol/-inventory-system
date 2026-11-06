"""#259 阶段 2 的对拍能力回归：扩展取数脚本必须可跑、且对拍看得见差异。

票面不可宽免项原文：「交付必须含全报表差异对拍——git archive 出基线树、同一份库两跑、
各报表逐字段比，**先人为造 N 处差异证明对拍看得见**，否则「0 差异」不算结论」。

本文件把这条钉成可重跑用例：脚本在仓内、造差异在用例里、判据不看人工结论。
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DUMP = ROOT / 'scripts' / 'dump_extended_reports.py'
DIFF = ROOT / 'scripts' / 'check_sign_pool_diff.py'


def test_extended_dump_script_is_in_repo_and_runnable():
    """票面点名的扩展面（现金流/增值税/申报）取数入口必须在仓内，不是一次性脚本。"""
    assert DUMP.is_file(), '扩展对拍取数脚本未落仓：scripts/dump_extended_reports.py'
    result = subprocess.run(
        [sys.executable, str(DUMP), '--help'],
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    assert result.returncode == 0, result.stderr
    for flag in ('--tree', '--db', '--out'):
        assert flag in result.stdout, f'缺少参数 {flag}，与 check_sign_pool_diff.py dump 接口不一致'


def test_dump_payload_excludes_false_diff_sources():
    """对拍内容不许含必然不同的东西（树路径、对象 repr 的元数据字段）。"""
    source = DUMP.read_text(encoding='utf-8')
    # 树路径必然不同，写进 payload 就是一条永远存在的假差异
    assert '"tree": str(tree)' not in source, 'payload 里写入了树路径（假差异源）'
    # 元数据标记字段要排除，否则类新增字段会让数值对拍报红
    assert '_METADATA_FIELDS' in source, '缺少元数据字段排除集'
    assert 'ref_date_assumed' in source, 'ref_date_assumed 未登记为元数据字段'


class Test对拍看得见差异:
    """先人为造差异，证明对拍不是「永远 0 差异」的空壳。"""

    @pytest.fixture
    def base_payload(self, tmp_path):
        payload = {
            'cases': {
                'account-1': {
                    'cash_flow_statement': {
                        'beginning_cash_balance': 'D:0.00',
                        'cf_details': {'CF01': 'D:0.00'},
                    },
                    'vat_aggregate': {'input_tax_l1': 'D:0'},
                }
            }
        }
        path = tmp_path / 'base.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path, payload

    def _diff(self, a: Path, b: Path):
        result = subprocess.run(
            [sys.executable, str(DIFF), 'diff', '--a', str(a), '--b', str(b)],
            capture_output=True, text=True, encoding='utf-8', errors='replace')
        return result.returncode, result.stdout + result.stderr

    def test_同一份数据对拍为0差异(self, base_payload, tmp_path):
        path, _ = base_payload
        rc, out = self._diff(path, path)
        assert rc == 0, out
        assert '0 差异' in out, out

    def test_改一个金额必须被检出(self, base_payload, tmp_path):
        path, payload = base_payload
        payload['cases']['account-1']['cash_flow_statement']['beginning_cash_balance'] = 'D:99.99'
        mutated = tmp_path / 'm1.json'
        mutated.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        rc, out = self._diff(path, mutated)
        assert rc == 1, out
        assert 'beginning_cash_balance' in out, out

    def test_分位差异也必须被检出(self, base_payload, tmp_path):
        """`0.00` 与 `0.0` 是不同分位，对拍不许把它们当成相等。"""
        path, payload = base_payload
        payload['cases']['account-1']['cash_flow_statement']['cf_details']['CF01'] = 'D:0.0'
        mutated = tmp_path / 'm2.json'
        mutated.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        rc, out = self._diff(path, mutated)
        assert rc == 1, out
        assert 'CF01' in out, out

    def test_增值税聚合差异必须被检出(self, base_payload, tmp_path):
        path, payload = base_payload
        payload['cases']['account-1']['vat_aggregate']['input_tax_l1'] = 'D:1.00'
        mutated = tmp_path / 'm3.json'
        mutated.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        rc, out = self._diff(path, mutated)
        assert rc == 1, out
        assert 'input_tax_l1' in out, out
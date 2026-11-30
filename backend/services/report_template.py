"""税务.xls模板定位、填充及回读核对；只处理调用方提供的字节。"""
from __future__ import annotations

import hashlib
import io
import json
import re
import math
from decimal import Decimal

import xlrd
from xlutils.filter import XLRDReader, XLWTWriter, process

from errors import BusinessError, ErrorCode
from utils import _d, Q2
from utils.price import ROUND_HALF_UP

SHEETS = {'balance_sheet': '资产负债表', 'income_statement': '利润表', 'cash_flow_statement': '现金流量表'}
ALIASES = {
    'end_amount': {'期末余额', '期末数'}, 'start_amount': {'年初余额', '年初数'},
    'period_amount': {'本期金额', '本期数', '本月金额', '本季度金额'},
    'cumulative_amount': {'本年累计金额', '本年累计数', '本年金额'},
    'prior_amount': {'上年金额', '上年累计金额', '上年数'},
}
# 官方月季报模板的所属期标签是“所属期起/止”，自造模板常见全称“税款所属期起/止”，
# 两种写法都识别为同一字段；同一字段出现两处才报错。
METADATA = {'纳税人识别号': 'taxpayer_id', '纳税人名称': 'taxpayer_name',
            '税款所属期起': 'period_start', '所属期起': 'period_start',
            '税款所属期止': 'period_end', '所属期止': 'period_end'}


def _normal(value):
    return re.sub(r'[\s：:（）()]', '', str(value))


def _invalid(reason):
    raise BusinessError(code=ErrorCode.REPORT_TEMPLATE_INVALID, data={'reason': reason})


def _open(content):
    if not content or len(content) > 5 * 1024 * 1024:
        _invalid('请选择不超过5MB的.xls模板')
    try:
        return xlrd.open_workbook(file_contents=content, formatting_info=True)
    except Exception:
        # 第三方解析器的异常不直接展示给用户，也不尝试执行或转换文件。
        _invalid('无法读取.xls模板，请使用税务局导出的普通.xls文件')


def _metadata_targets(sheet):
    targets = {}
    for row in range(min(sheet.nrows, 20)):
        for col in range(sheet.ncols):
            label = _normal(sheet.cell_value(row, col))
            if label not in METADATA:
                continue
            target_col = col + 1
            for r0, r1, c0, c1 in sheet.merged_cells:
                if r0 <= row < r1 and c0 <= col < c1:
                    target_col = c1
                    break
            if target_col >= sheet.ncols or _normal(sheet.cell_value(row, target_col)) in METADATA:
                _invalid(f'{sheet.name}的{label}没有独立填写位置')
            key = METADATA[label]
            if key in targets:
                _invalid(f'{sheet.name}的{label}出现多处，无法确定填写位置')
            targets[key] = row, target_col
    if set(targets) != set(METADATA.values()):
        _invalid(f'{sheet.name}缺少纳税人识别号、名称或税款所属期起止的独立表头')
    return targets


def _line_number(value):
    if isinstance(value, (int, float)) and math.isfinite(value) and value == int(value):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r'[0-9]+', value.strip()):
        return int(value)
    return None


def _layout(sheet, items, fields):
    required = {item['line_no'] for item in items}
    positions = {}
    for header_row in range(sheet.nrows):
        line_columns = [col for col in range(sheet.ncols) if _normal(sheet.cell_value(header_row, col)) == '行次']
        for index, line_col in enumerate(line_columns):
            boundary = line_columns[index + 1] if index + 1 < len(line_columns) else sheet.ncols
            amounts = {}
            for field in fields:
                columns = [col for col in range(line_col + 1, boundary)
                           if _normal(sheet.cell_value(header_row, col)) in ALIASES[field]]
                if len(columns) != 1:
                    _invalid(f'{sheet.name}的行次列旁缺少唯一的{next(iter(sorted(ALIASES[field])))}列标题')
                amounts[field] = columns[0]
            for row in range(header_row + 1, sheet.nrows):
                number = _line_number(sheet.cell_value(row, line_col))
                if number not in required:
                    continue
                if number in positions:
                    if positions[number]['row'] != row or positions[number]['line_col'] != line_col:
                        _invalid(f'{sheet.name}第{number}行次重复，不能确定金额位置')
                    continue
                positions[number] = {'row': row, 'line_col': line_col, 'amounts': amounts}
    missing = required - positions.keys()
    if missing:
        _invalid(f'{sheet.name}缺少行次：' + '、'.join(str(number) for number in sorted(missing)))
    return positions


def _parse(content, report):
    book = _open(content)
    writes = []
    layouts = []
    for key, title in SHEETS.items():
        candidates = [index for index, sheet in enumerate(book.sheets()) if title in _normal(sheet.name)]
        if len(candidates) != 1:
            _invalid(f'需要唯一的{title}工作表，当前找到{len(candidates)}个')
        index = candidates[0]
        sheet = book.sheet_by_index(index)
        if sheet.nrows > 2000:
            _invalid(f'{title}行数超过支持范围')
        units = [str(sheet.cell_value(row, col)) for row in range(min(sheet.nrows, 20)) for col in range(sheet.ncols)
                 if '单位' in str(sheet.cell_value(row, col))]
        labels = [_normal(value) for value in units]
        if (not any(re.search(r'单位(?:人民币)?元(?:[，,、至列]|$)', value) for value in labels)
                or any(re.search(r'单位(?:人民币)?(?:千|万|百|亿|美|欧|港|日)', value) for value in labels)):
            _invalid(f'{title}须明确金额单位为元，不自动换算其他单位模板')
        fields = ('end_amount', 'start_amount') if key == 'balance_sheet' else (
            ('cumulative_amount', 'prior_amount') if report['report_type'] == 'annual' else ('period_amount', 'cumulative_amount'))
        layout = _layout(sheet, report[key], fields)
        for item in report[key]:
            position = layout[item['line_no']]
            for field, col in position['amounts'].items():
                if item[field] is not None:
                    writes.append((index, position['row'], col, _d(item[field]).quantize(Q2, rounding=ROUND_HALF_UP)))
        for field, (row, col) in _metadata_targets(sheet).items():
            writes.append((index, row, col, str(report[field])))
        layouts.append({'sheet': sheet.name, 'line_count': len(layout), 'columns': list(fields)})
    return book, writes, layouts


def _gate_signature(gate: dict | None):
    """只把稳定字段放进指纹，避免每次重新计算时时间戳变化导致预检作废。"""
    if gate is None:
        return None
    return {
        'ready': gate.get('ready'),
        'report_ready': gate.get('report_ready'),
        'blockers': [{
            'kind': item.get('kind'), 'warning_id': item.get('warning_id'),
            'code': item.get('code'), 'status': item.get('status'),
            'category': item.get('category'),
        } for item in gate.get('blockers') or []],
    }


def preview_template(content: bytes, filename: str, report: dict,
                     gate: dict | None = None) -> dict:
    """验证所选模板并绑定当前报表；无法唯一定位时返回模板错误。"""
    _, _, layouts = _parse(content, report)
    template_hash = hashlib.sha256(content).hexdigest()
    ready = report['precheck']['ready'] and (gate is None or gate.get('ready'))
    payload = json.dumps({'report': report, 'template_sha256': template_hash,
                          'gate': _gate_signature(gate)}, sort_keys=True,
                         ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return {'ready': ready, 'report': report, 'gate': gate,
            'template': {'filename': filename, 'sha256': template_hash, 'sheets': layouts},
            'fingerprint': hashlib.sha256(payload.encode('utf-8')).hexdigest()}


def export_template(content: bytes, filename: str, report: dict, expected_fingerprint: str,
                    gate: dict | None = None) -> bytes:
    """按已预检内容生成并回读核对；过期、待确认或核对失败时阻断下载。"""
    preview = preview_template(content, filename, report, gate)
    if not expected_fingerprint or preview['fingerprint'] != expected_fingerprint:
        raise BusinessError(code=ErrorCode.REPORT_PREVIEW_STALE)
    if not preview['ready']:
        raise BusinessError(code=ErrorCode.REPORT_NOT_READY, data={
            'issues': report['precheck']['issues'],
            'blockers': (gate or {}).get('blockers') or [],
        })
    book, writes, _ = _parse(content, report)
    writer = XLWTWriter()
    process(XLRDReader(book, 'selected.xls'), writer)
    workbook = writer.output[0][1]
    for index, row, col, value in writes:
        style = writer.style_list[book.sheet_by_index(index).cell_xf_index(row, col)]
        workbook.get_sheet(index).write(row, col, float(value) if isinstance(value, Decimal) else value, style)
    output = io.BytesIO()
    workbook.save(output)
    result = output.getvalue()
    verified = _open(result)
    for index, row, col, value in writes:
        actual = verified.sheet_by_index(index).cell_value(row, col)
        if (_d(actual).quantize(Q2, rounding=ROUND_HALF_UP) != value if isinstance(value, Decimal) else actual != value):
            raise BusinessError(code=ErrorCode.REPORT_EXPORT_VERIFICATION_FAILED)
    return result

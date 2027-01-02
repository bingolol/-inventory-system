"""#29 外部警告翻译：把粘贴文字解析成 #38 警告项预览，不写库、不猜分类。"""
from __future__ import annotations

import re
from decimal import Decimal
from utils.price import ROUND_HALF_UP

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_LABELS, STATEMENT_PREFIX, STATEMENTS, UNIT_QUANT,
    anchor_key, format_amount, normalize_amount, suggest_category,
)
from services.report_versions import current_report, load_version

PREFIX_WORDS = re.compile(r'^(?:[一二三四五六七八九十]+、|减：|加：|其中：|其中:)')
PARENS = re.compile(r'[（(][^）)]*[）)]')
DATE = re.compile(r'\d{4}-\d{1,2}-\d{1,2}')
PERCENT = re.compile(r'-?\d[\d,，]*(?:\.\d+)?%')
NUMBER = re.compile(r'-?\d[\d,，]*(?:\.\d+)?')
SEPARATORS = re.compile(r'\t+|\|+| {2,}')
LEADING_SERIAL = re.compile(r'^\s*\d+\s*(?=[\t|]|[\u4e00-\u9fff])')
HEADER_WORDS = (
    ('上年累计', 'prior_cumulative'),
    ('上期累计', 'prior_cumulative'),
    ('本年累计', 'cumulative'),
    ('本期', 'period'),
    ('本月', 'period'),
    ('本季', 'period'),
    ('累计', 'cumulative'),
)
NEGATIVE_RESULTS = ('不相等', '不一致', '不通过', '不符')
POSITIVE_RESULTS = ('相等', '一致', '通过', '相符')


def normalize_row_name(name) -> str:
    text = str(name or '').strip()
    text = PARENS.sub('', text)
    text = PREFIX_WORDS.sub('', text)
    return re.sub(r'[\s\u3000：:、]', '', text)


def _row_lookup(report: dict) -> dict:
    lookup = {}
    for statement in STATEMENTS:
        for row in report.get(statement) or []:
            key = normalize_row_name(row.get('name'))
            if key:
                lookup.setdefault(key, []).append((statement, row))
    return lookup


def _match_row(label: str, lookup: dict):
    normalized = normalize_row_name(label)
    best = None
    for key, rows in lookup.items():
        if key in normalized and (best is None or len(key) > len(best[0])):
            best = (key, rows)
    return best


def _header_columns(line: str):
    if NUMBER.search(PERCENT.sub(' ', DATE.sub(' ', line))):
        return None
    cells = [cell.strip() for cell in SEPARATORS.split(line) if cell.strip()]
    if len(cells) < 2:
        return None
    order = []
    for cell in cells:
        for word, name in HEADER_WORDS:
            if word in cell:
                if name not in order:
                    order.append(name)
                break
    return order if len(order) >= 2 else None


def _label_and_numbers(line: str):
    text = LEADING_SERIAL.sub('', line.strip())
    clean = PERCENT.sub(' ', DATE.sub(' ', text))
    numbers = list(NUMBER.finditer(clean))
    if not numbers:
        return text, []
    label = clean[:numbers[0].start()].strip(' \t|:：、')
    return label or text, [match.group() for match in numbers]


def _amounts(values: list[str], unit: str) -> list[Decimal]:
    return [normalize_amount(value, unit) for value in values]


def _map_values(values: list[Decimal], order):
    if order:
        mapped = {key: values[index] for index, key in enumerate(order) if index < len(values)}
        if mapped:
            return mapped
    if len(values) >= 3:
        return {'cumulative': values[0], 'period': values[1], 'prior_cumulative': values[2]}
    if len(values) == 2:
        return {'current': values[0], 'expected': values[1]}
    return {'current': values[0]}


def _result_word(line: str) -> str:
    for word in NEGATIVE_RESULTS:
        if word in line:
            return word
    for word in POSITIVE_RESULTS:
        if word in line:
            return word
    return ''


def _load_report(db: Session, account_id: int, data) -> dict:
    expected_anchor = anchor_key(data.report_type, data.period_start, data.period_end)
    if data.anchor_key and data.anchor_key != expected_anchor:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': 'anchor_key 与报表类型/属期不一致'})
    if data.version_id is not None:
        version = load_version(db, account_id, data.version_id)
        if (version.report_type != data.report_type
                or version.period_start != data.period_start
                or version.period_end != data.period_end):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': 'version_id 与报表类型/属期不一致'})
        return version.snapshot
    report = current_report(db, account_id, data.report_type, data.period_end)
    if report['period_start'] != data.period_start or report['period_end'] != data.period_end:
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': '属期与当前报表不一致'})
    return report


def translate(db: Session, account_id: int, data) -> dict:
    report = _load_report(db, account_id, data)
    lookup = _row_lookup(report)
    order = None
    items, unmatched = [], []
    headers = 0
    lines = [line for line in data.raw_text.splitlines() if line.strip()]

    for index, line in enumerate(lines):
        header = _header_columns(line)
        if header:
            order = header
            headers += 1
            continue
        label, values = _label_and_numbers(line)
        matched = _match_row(label, lookup) if label else None
        if matched is None:
            unmatched.append({'index': index, 'raw': line.strip(),
                              'reason': '找不到对应报表行'})
            continue
        _key, rows = matched
        if len(rows) > 1:
            unmatched.append({
                'index': index, 'raw': line.strip(),
                'reason': '同名行出现在多个报表，请手工选择',
                'candidates': [f'{STATEMENT_PREFIX[statement]}-{row["line_no"]}' for statement, row in rows],
            })
            continue
        statement, row = rows[0]
        if not values:
            unmatched.append({'index': index, 'raw': line.strip(),
                              'reason': '没有可识别的金额'})
            continue
        mapped = _map_values(_amounts(values, data.unit), order)
        if 'cumulative' in mapped:
            current = mapped.get('cumulative')
            period = mapped.get('period')
            prior = mapped.get('prior_cumulative')
            expected = ((period + prior).quantize(UNIT_QUANT[data.unit], rounding=ROUND_HALF_UP)
                        if period is not None and prior is not None else None)
            column_code = 'cumulative_amount'
        else:
            current = mapped.get('current')
            expected = mapped.get('expected')
            column_code = DEFAULT_COLUMN[statement]
        # The result label is a separate piece of external evidence, not an
        # amount source. Keep the supplied/derived expected amount (or unknown)
        # even when the pasted result text claims equality.
        result_word = _result_word(line)
        if current is None:
            unmatched.append({'index': index, 'raw': line.strip(),
                              'reason': '没有可比较的当前值'})
            continue
        mismatch = expected is None or current != expected
        suggested, suggestion_reason = suggest_category(
            data.source, current, expected, 'pending_confirm',
        )
        items.append({
            'index': index,
            'statement': statement,
            'statement_label': STATEMENT_LABELS[statement],
            'line_no': row.get('line_no'),
            'row_code': f'{STATEMENT_PREFIX[statement]}-{row.get("line_no")}',
            'column_code': column_code,
            'field_label': row.get('name'),
            'current_value': format_amount(current, data.unit),
            'expected_value': format_amount(expected, data.unit),
            'unit': data.unit,
            'page_values': {
                'cumulative': format_amount(mapped.get('cumulative'), data.unit),
                'period': format_amount(mapped.get('period'), data.unit),
                'prior_cumulative': format_amount(mapped.get('prior_cumulative'), data.unit),
                'result': result_word,
            },
            'source_text': line.strip(),
            'category': 'pending_confirm',
            'suggested_category': suggested,
            'suggestion_reason': suggestion_reason,
            'matched': True,
        })

    return {
        'items': items,
        'unmatched': unmatched,
        'summary': {'parsed': len(lines) - headers, 'matched': len(items),
                    'unmatched': len(unmatched), 'headers': headers},
    }

"""只读本机文字层，输出可核对候选；不推断业务事实或执行入账。

两路解析合并出候选：
1. 传统路径：按 PDF 文字流逐行匹配（顺序正常的版式）。
2. 坐标路径：用 pypdf visitor_text 取每个文字块的 (x, y)，按基线重建视觉行，
   以购/销列锚点归属买卖双方、以表头列锚点解析明细、以标签-值坐标带配对
   修复全电发票常见的乱序文字流（标签与值分属不同绘制批次）。
两路对同一字段给出相同值时互相印证；不同值时保留警告交人工核对。
"""
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from pypdf import PdfReader
from utils.price import line_amount_from, RECONCILE_TOLERANCE, ROUND_HALF_UP

MONEY = r'[+-]?\d[\d,]*(?:\.\d+)?'
FIELD_LABELS = {
    'invoice_no': '发票号码', 'issue_date': '开票日期', 'invoice_type': '发票类型',
    'buyer_name': '购买方名称', 'seller_name': '销售方名称',
    'buyer_tax_id': '购买方税号', 'seller_tax_id': '销售方税号',
    'amount_without_tax': '不含税金额', 'tax_amount': '税额', 'amount_with_tax': '价税合计',
    'tax_rate': '税率',
}
# 明细表头 → 结果键（坐标路径按最近列锚点归属）
ITEM_COLUMNS = [('项目名称', 'name'), ('规格型号', 'specification'), ('单位', 'unit'),
                ('数量', 'quantity'), ('单价', 'unit_price'), ('金额', 'amount_without_tax'),
                ('税率', 'tax_rate'), ('税额', 'tax_amount')]
_LABEL_SPAN = re.compile(r'(?:名\s*称\s*[:：]?|(?:纳税人识别号|统一社会信用代码)[^\s:：]*[:：]?)$')
_HEADER_LABEL_RE = re.compile(r'项目名称|规格型号|单\s*位|数\s*量|单\s*价|金\s*额|税率|税额|征收率')


def _money(text):
    try:
        amount = Decimal(text.replace(',', ''))
        if len(amount.as_tuple().digits) > 12 or amount != amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):
            return None
        return format(amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP), 'f')
    except (InvalidOperation, ValueError):
        return None


class _Candidates:
    """收集字段候选；同值多来源互相印证，不同值保留待人工核对。"""

    def __init__(self, result):
        self.result = result
        self.candidates = {}
        self.incomplete_invoice_no = False

    def offer(self, name, value, page, text):
        if value is None:
            self.result['warnings'].append('票面数值无法识别，请核对原件。')
            return
        self.candidates.setdefault(name, []).append({'value': value, 'page': page, 'text': text})

    def incomplete_number(self, page, text):
        self.incomplete_invoice_no = True
        warning = f'第{page}页发票号码不完整或有歧义，未自动选择：{text}'
        if warning not in self.result['warnings']:
            self.result['warnings'].append(warning)

    def consolidate(self):
        for name, values in self.candidates.items():
            if name == 'invoice_no' and self.incomplete_invoice_no:
                continue
            if len({entry['value'] for entry in values}) == 1:
                self.result['fields'][name] = values[0]
            else:
                label = FIELD_LABELS.get(name, name)
                self.result['warnings'].append(f'字段{label}存在多个不同候选，未自动选择，请核对原件。')


def _page_spans(page):
    """visitor_text 收集词级文字块坐标：[(y, x, text, size), ...]。"""
    spans = []

    def visitor(text, cm, tm, font_dict, font_size):
        for piece in (text or '').splitlines():
            piece = piece.strip()
            if not piece:
                continue
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            spans.append((y, x, piece, font_size or 10.0))

    try:
        page.extract_text(visitor_text=visitor)
    except Exception:
        return []
    return spans


class _VisualLine:
    __slots__ = ('y', 'spans')

    def __init__(self, y):
        self.y = y
        self.spans = []

    def text(self):
        parts = []
        prev_end = None
        for x, piece, size in sorted(self.spans, key=lambda s: s[0]):
            if prev_end is not None and x - prev_end > max(1.2, size * 0.18):
                parts.append(' ')
            parts.append(piece)
            prev_end = x + len(piece) * size * (1.0 if piece.isascii() else 0.55)
        return ''.join(parts).strip()


def _visual_lines(spans):
    """按基线聚成视觉行（页坐标 y 向上），行内按 x 排序。"""
    lines = []
    for y, x, piece, size in sorted(spans, key=lambda s: (-s[0], s[1])):
        for line in lines:
            if abs(line.y - y) <= max(1.5, size * 0.5):
                if (x, piece, size) not in line.spans:
                    line.spans.append((x, piece, size))
                break
        else:
            line = _VisualLine(y)
            line.spans.append((x, piece, size))
            lines.append(line)
    return lines


def _unparsed(result):
    result['_unparsed_details'] = result.get('_unparsed_details', 0) + 1


def _invoice_number(value):
    """Join only a complete eight-digit paper or twenty-digit electronic number."""
    groups = re.findall(r'[0-9]+', value)
    compact = ''.join(groups)
    return compact if len(compact) in (8, 20) else None


_INVOICE_NUMBER_RUN = r'([0-9]+(?:[ \t\u3000]+[0-9]+)*)'


def _parse_line_text(raw, page_no, box, *, numbers=True, details=True):
    """一行文字套字段正则（传统文字流与重建视觉行共用）。"""
    line = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', raw).strip()
    if not line:
        return
    if numbers:
        for fragment in re.findall(r'发票(?:号码|号)\s*[:：]?\s*' + _INVOICE_NUMBER_RUN, line):
            number = _invoice_number(fragment)
            if number is None:
                box.incomplete_number(page_no, raw)
            else:
                box.offer('invoice_no', number, page_no, raw)
    for issued in re.finditer(r'开票日期\s*[:：]?\s*(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})', line):
        try:
            box.offer('issue_date', date(*map(int, issued.groups())).isoformat(), page_no, raw)
        except ValueError:
            pass
    if '增值税专用发票' in line or ('专用发票' in line and '普通' not in line):
        box.offer('invoice_type', 'special', page_no, raw)
    if '普通发票' in line:
        box.offer('invoice_type', 'ordinary', page_no, raw)
    for section in re.split(r'(?=(?:购买方|购方|销售方|销方)(?:信息|名称|纳税人识别号|统一社会信用代码|税号|[:：]|$))', line):
        party = 'buyer' if re.match(r'^(?:购买方|购方)', section) else 'seller' if re.match(r'^(?:销售方|销方)', section) else None
        if not party:
            continue
        for name in re.finditer(r'名\s*称\s*[:：]\s*(.+?)(?=\s{2,}|名\s*称\s*[:：]|纳税人识别号|统一社会信用代码|$)', section):
            box.offer(party + '_name', name[1].strip(), page_no, raw)
        for tax_id in re.finditer(r'(?:纳税人识别号|统一社会信用代码)\s*[:：]?\s*([A-Z0-9]{15,20})(?![A-Z0-9])', section):
            box.offer(party + '_tax_id', tax_id[1], page_no, raw)
    if '价税合计' in line or '（小写）' in line or '(小写)' in line:
        for amount in re.finditer(r'(?:小写[）)]?\s*[:：]?\s*|价税合计\s*[:：]\s*)[¥￥]?\s*(' + MONEY + ')', line):
            box.offer('amount_with_tax', _money(amount[1]), page_no, raw)
    elif re.match(r'^合\s*计\s*[:：]?\s*[¥￥]', line):
        amounts = re.findall(r'[¥￥]\s*(' + MONEY + ')', line)
        if len(amounts) == 2:
            box.offer('amount_without_tax', _money(amounts[0]), page_no, raw)
            box.offer('tax_amount', _money(amounts[1]), page_no, raw)
    for label, field in (('不含税合计', 'amount_without_tax'), ('税额合计', 'tax_amount')):
        for match in re.finditer(label + r'\s*[:：]?\s*[¥￥]?\s*(' + MONEY + ')', line):
            box.offer(field, _money(match[1]), page_no, raw)
    # 明细：右侧固定列（顺序正常的版式）；少于7个 token 的行可能是换行品名碎片，
    # 交由坐标路径按列锚点解析，这里不记失败。
    if not details:
        return
    tokens = raw.split()
    if line.startswith('*'):
        if len(tokens) < 8:
            _unparsed(box.result)
            return
        else:
            try:
                rate = tokens[-2]
                amount = _money(tokens[-3])
                tax = _money(tokens[-1])
                if rate.endswith('%') and amount is not None and tax is not None:
                    box.result.setdefault('_detail_rows', []).append({
                        'name': ' '.join(tokens[:-7]) or tokens[0],
                        'specification': tokens[-7], 'unit': tokens[-6],
                        'quantity': str(Decimal(tokens[-5])), 'unit_price': str(Decimal(tokens[-4].replace(',', ''))),
                        'amount_without_tax': amount,
                        'tax_rate': str(Decimal(rate[:-1]) / 100), 'tax_amount': tax,
                        'page': page_no, 'text': raw,
                    })
                else:
                    _unparsed(box.result)
            except (InvalidOperation, ValueError):
                _unparsed(box.result)


def _is_numericish(piece):
    return bool(re.fullmatch(r'[+-]?[\d,]+(?:\.\d+)?%?', piece))


def _nearest_anchor(anchors, x):
    return min(anchors, key=lambda a: abs(a[0] - x))[1]


def _detail_header_anchors(lines):
    """明细表头锚点：项目名称与其余列常分画在两条基线上，取 ±12pt 带合并。"""
    header_line = None
    for candidate in lines:
        if '项目名称' in re.sub(r'\s+', '', candidate.text()):
            header_line = candidate
            break
    if header_line is None:
        return []
    anchors = []
    for line in lines:
        if abs(line.y - header_line.y) > 12:
            continue
        for x, piece, _size in line.spans:
            stripped = re.sub(r'\s+', '', piece)
            for label, key in ITEM_COLUMNS:
                if label in stripped:
                    anchors.append((x, key))
    return anchors


def _parse_detail_rows(lines, page_no, box):
    """明细行：'*'行 + 表头列锚点入桶；表头标签行/换行错位的值与品名一并回收。

    全电票常把税额画在表头标签基线、品名换行到相邻行：±16pt 内的邻近行
    数字只填主行没填到的空桶（防多行表格重复计），非数字并入品名。
    """
    anchors = _detail_header_anchors(lines)
    numeric_anchors = [(x, key) for x, key in anchors if key in ('quantity', 'unit_price', 'amount_without_tax', 'tax_rate', 'tax_amount')]
    # 表头各列 x 几乎重合（顺序版式整行绘制）时没有可用的列几何，交给传统路径
    if len({round(x, 1) for x, _key in numeric_anchors}) < 3:
        for line in lines:
            _parse_line_text(line.text(), page_no, box, numbers=False)
        return
    for line in lines:
        if not any(piece.startswith('*') for _x, piece, _s in line.spans):
            continue
        if not numeric_anchors:
            _unparsed(box.result)
            continue
        rate_value = None
        buckets = {'quantity': [], 'unit_price': [], 'amount_without_tax': [], 'tax_amount': []}
        name_parts = []
        for x, piece, _size in sorted(line.spans, key=lambda s: s[0]):
            if piece.startswith('*'):
                name_parts.append(piece)
            elif piece.endswith('%'):
                rate_value = piece
            elif re.fullmatch(MONEY, piece):
                buckets[_nearest_anchor(numeric_anchors, x)].append((x, piece))
            elif not _HEADER_LABEL_RE.search(piece):
                name_parts.append(piece)
        for other in lines:
            if (other is line or abs(other.y - line.y) > 16
                    or any(piece.startswith('*') for _x, piece, _size in other.spans)):
                continue
            for x, piece, _size in other.spans:
                if piece.endswith('%'):
                    if rate_value is None:
                        rate_value = piece
                elif re.fullmatch(MONEY, piece):
                    key = _nearest_anchor(numeric_anchors, x)
                    if not buckets[key]:
                        buckets[key].append((x, piece))
                elif not _HEADER_LABEL_RE.search(piece):
                    name_parts.append(piece)
        try:
            quantity, unit_price = _split_quantity_and_price(buckets)
            if rate_value is None:
                raise InvalidOperation
            row = {
                'name': ' '.join(name_parts).strip(),
                'specification': '', 'unit': '',
                'quantity': str(Decimal(quantity.replace(',', ''))),
                'unit_price': str(Decimal(unit_price.replace(',', ''))),
                'amount_without_tax': _money(buckets['amount_without_tax'][0][1]),
                'tax_rate': str(Decimal(rate_value[:-1]) / 100),
                'tax_amount': _money(buckets['tax_amount'][0][1]),
                'page': page_no, 'text': line.text(),
            }
            product = line_amount_from(row['quantity'], row['unit_price'])
            if abs(product - Decimal(row['amount_without_tax'])) > RECONCILE_TOLERANCE:
                raise InvalidOperation
        except (KeyError, IndexError, InvalidOperation, ValueError, TypeError):
            _unparsed(box.result)
            continue
        if row['name'] and row['amount_without_tax'] and row['tax_amount']:
            box.result.setdefault('_detail_rows', []).append(row)
        else:
            _unparsed(box.result)


def _split_quantity_and_price(buckets):
    """数量/单价列锚点相距过近时可能并入同桶：小数少的作数量、多的作单价。"""
    def decimals(piece):
        return len(piece.split('.')[1]) if '.' in piece else 0
    values = [piece for _x, piece in buckets['quantity']] + [piece for _x, piece in buckets['unit_price']]
    if len(values) < 2:
        raise InvalidOperation
    values.sort(key=decimals)
    return values[0], values[-1]


def _parse_visual(lines, page_no, box):
    """坐标路径：购/销列归属、表头列锚点明细、标签-值带配对、合计与小写金额带收拢。"""
    buyer_x = seller_x = None
    for line in lines:
        for x, piece, _size in line.spans:
            if piece == '购' and buyer_x is None:
                buyer_x = x
            elif piece == '销' and seller_x is None:
                seller_x = x

    def party_of(label_x, size):
        if buyer_x is not None and seller_x is not None:
            mid = label_x + min(len('统一社会信用代码/纳税人识别号：'), 8) * size * 0.55
            return 'buyer' if abs(mid - buyer_x) < abs(mid - seller_x) else 'seller'
        return None

    # 名称/税号：标签与值可在同一视觉行，也可在相邻行的同一列区间
    label_positions = []
    for line in lines:
        line_spans = sorted(line.spans, key=lambda s: s[0])
        for index, (x, piece, size) in enumerate(line_spans):
            if not _LABEL_SPAN.search(piece):
                continue
            party = party_of(x, size)
            if party is None:
                continue
            value = None
            for vx, vpiece, _vs in line_spans[index + 1:]:
                if _LABEL_SPAN.search(vpiece):
                    break
                value = vpiece
                break
            if value is None:
                # 标签行内没有值：在 ±12pt 带内、标签列右侧最近的非标签块里找
                best = None
                for other in lines:
                    if other is line or abs(other.y - line.y) > 12:
                        continue
                    for vx, vpiece, _vs in other.spans:
                        if _LABEL_SPAN.search(vpiece) or vx < x or vx - x > 160:
                            continue
                        distance = abs(other.y - line.y) + (vx - x) * 0.2
                        if best is None or distance < best[0]:
                            best = (distance, vpiece)
                value = best[1] if best else None
            if value:
                if piece.startswith('名') or '名 称' in piece or re.fullmatch(r'名\s*称\s*[:：]?', piece):
                    if len(value) >= 4:
                        box.offer(party + '_name', value, page_no, line.text())
                else:
                    for tax_id in re.findall(r'[A-Z0-9]{15,20}', value):
                        box.offer(party + '_tax_id', tax_id, page_no, line.text())

    # 明细行：'*'行 + 表头列锚点入桶（表头带合并、名称换行回收、数量/单价语义校验）
    _parse_detail_rows(lines, page_no, box)

    # 标签-值带配对：发票号码/开票日期的值常画在标签下方另一行
    patterns = (('发票号码', 'invoice_no', _INVOICE_NUMBER_RUN),
                ('开票日期', 'issue_date', r'(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})'))
    for label_text, field, pattern in patterns:
        for line in lines:
            for x, piece, _size in line.spans:
                if label_text not in piece or re.search(pattern, piece):
                    continue
                for other in lines:
                    if other is line or abs(other.y - line.y) > 12:
                        continue
                    for vx, vpiece, _vs in other.spans:
                        if abs(vx - x) > 60:
                            continue
                        match = (re.fullmatch(pattern, vpiece) if field == 'invoice_no'
                                 else re.search(pattern, vpiece))
                        if not match:
                            continue
                        if field == 'issue_date':
                            try:
                                box.offer(field, date(*map(int, match.groups())).isoformat(), page_no, vpiece)
                            except ValueError:
                                pass
                        else:
                            number = _invoice_number(match.group(1))
                            if number is None:
                                box.incomplete_number(page_no, other.text())
                            else:
                                box.offer(field, number, page_no, other.text())

    # 合计：金额与"合/计"标签常分属相邻行（标签可能竖排单字），以金额行找标签
    # 价税合计（小写）：金额画在标签相邻行，按 y 带收拢
    for line in lines:
        text = line.text()
        compact = re.sub(r'\s+', '', text)
        if '价税' not in compact:
            amounts_on_line = sorted({(x, value) for x, piece, _s in line.spans
                                      if x > 250 and re.fullmatch(MONEY, piece)
                                      for value in [_money(piece)] if value is not None})
            if len({value for _x, value in amounts_on_line}) == 2:
                own_label = '合' in compact and '计' in compact
                near_label = any(other is not line and abs(other.y - line.y) <= 10
                                 and re.sub(r'\s+', '', other.text()) in ('合', '计', '合计')
                                 for other in lines)
                if own_label or near_label:
                    # 金额列在税额列左侧，按列位置取值，不按数值大小
                    ordered = sorted(amounts_on_line, key=lambda pair: pair[0])
                    box.offer('amount_without_tax', ordered[0][1], page_no, text)
                    box.offer('tax_amount', ordered[-1][1], page_no, text)
        if '（小写）' in text or '(小写)' in text:
            band = [(x, piece) for other in lines if abs(other.y - line.y) <= 10
                    for x, piece, _s in other.spans]
            for x, piece in sorted(band, key=lambda s: s[0]):
                cleaned = piece.replace('¥', '').replace('￥', '').strip()
                if re.fullmatch(MONEY, cleaned):
                    box.offer('amount_with_tax', _money(cleaned), page_no, text)


def extract_invoice_text(filename):
    result = {'status': 'manual', 'fields': {}, 'items': [], 'pages': [], 'warnings': []}
    path = Path(filename)
    if path.suffix.lower() != '.pdf':
        result['warnings'].append('图片暂不自动识别，请查看原件手动填写。')
        return result
    try:
        if path.stat().st_size > 20 * 1024 * 1024:
            result['warnings'].append('原件超过20MB，本机提取已停止，可继续手动填写。')
            return result
        reader = PdfReader(path)
        if reader.is_encrypted:
            result['warnings'].append('PDF已加密，请提供未加密原件或手动填写。')
            return result
        if len(reader.pages) > 20:
            result['warnings'].append('PDF超过20页，本机提取已停止，可继续手动填写。')
            return result
        box = _Candidates(result)
        for index, page in enumerate(reader.pages, 1):
            contents = page.get_contents()
            if contents and len(contents.get_data()) > 10 * 1024 * 1024:
                result['warnings'].append(f'第{index}页内容过大，未提取，请核对原件。')
                continue
            raw_text = page.extract_text() or ''
            result['pages'].append({'page': index, 'text': raw_text[:100000]})
            lines = _visual_lines(_page_spans(page))
            positioned_details = any(
                piece.startswith('*') for line in lines for _x, piece, _size in line.spans
            )
            positioned_numbers = any(
                re.search(r'发票(?:号码|号)', line.text()) for line in lines
            )
            for raw in raw_text.splitlines():
                _parse_line_text(raw, index, box, numbers=not positioned_numbers,
                                 details=not positioned_details)
            if lines:
                for line in lines:
                    _parse_line_text(line.text(), index, box, details=False)
                _parse_visual(lines, index, box)
                result['pages'][-1]['text'] = '\n'.join(line.text() for line in lines)[:100000]
    except Exception:
        # 不将文件错误当作上传失败：原件和其他资料仍可继续处理。
        result['warnings'].append('无法读取PDF文字层，原件已保留，请手动填写或更换文件。')
        return result

    box.consolidate()
    # Detail identity is the physical page/line. Never compare prices or names across rows.
    items = result.pop('_detail_rows', [])
    result['items'] = items
    unparsed_details = result.pop('_unparsed_details', 0)
    rates = {item['tax_rate'] for item in items if item.get('tax_rate')}
    if len(rates) == 1 and not unparsed_details:
        first = items[0]
        result['fields']['tax_rate'] = {'value': first['tax_rate'], 'page': first['page'], 'text': first['text']}
    elif len(rates) > 1:
        result['warnings'].append('存在多种税率，已保留逐行税额，不能用单一税率代替整票。')
    expected = {'invoice_no', 'issue_date', 'buyer_name', 'seller_name', 'amount_without_tax', 'tax_amount', 'amount_with_tax'}
    if expected <= result['fields'].keys() and items:
        result['status'] = 'extracted'
    elif result['fields'] or any(page['text'].strip() for page in result['pages']):
        result['status'] = 'partial'
        result['warnings'].append('仅提取到部分内容，缺失字段请按原件手动补全。')
    else:
        result['warnings'].append('未发现可用文字层，可能是扫描件，请按原件手动填写。')
    fields = result['fields']
    if {'amount_without_tax', 'tax_amount', 'amount_with_tax'} <= fields.keys():
        untaxed, tax, total = (Decimal(fields[key]['value']) for key in ('amount_without_tax', 'tax_amount', 'amount_with_tax'))
        if untaxed + tax != total:
            result['status'] = 'partial'
            result['warnings'].append('票面候选金额与税额相加后与价税合计不一致，请核对，系统不会改写金额。')
    if items:
        for key in ('amount_without_tax', 'tax_amount'):
            if key in fields and sum(Decimal(item[key]) for item in items) != Decimal(fields[key]['value']):
                result['status'] = 'partial'
                result['warnings'].append('已提取的明细与票面合计不一致，可能有遗漏行，请核对原件。')
                break
    if unparsed_details:
        result['status'] = 'partial'
        result['warnings'].append('部分明细列未能拆分，不能用单一税率代替整票，请核对原件。')
    if result['status'] != 'extracted':
        result['fields'].pop('tax_rate', None)
    return result

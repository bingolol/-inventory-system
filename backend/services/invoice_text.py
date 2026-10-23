"""只读本机文字层，输出可核对候选；不推断业务事实或执行入账。"""
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from pypdf import PdfReader

MONEY = r'[+-]?\d[\d,]*(?:\.\d{1,2})?'


def _money(text):
    return format(Decimal(text.replace(',', '')).quantize(Decimal('0.01')), 'f')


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
        for index, page in enumerate(reader.pages, 1):
            contents = page.get_contents()
            if contents and len(contents.get_data()) > 10 * 1024 * 1024:
                result['warnings'].append(f'第{index}页内容过大，未提取，请核对原件。')
                continue
            text = page.extract_text() or ''
            result['pages'].append({'page': index, 'text': text[:100000]})
    except Exception:
        # 不将文件错误当作上传失败：原件和其他资料仍可继续处理。
        result['warnings'].append('无法读取PDF文字层，原件已保留，请手动填写或更换文件。')
        return result

    candidates = {}

    def offer(name, value, page, text):
        candidates.setdefault(name, []).append({'value': value, 'page': page, 'text': text})

    for page in result['pages']:
        party = None
        for raw in page['text'].splitlines():
            line = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', raw).strip()
            if not line:
                continue
            source = (page['page'], raw)
            number = re.search(r'发票(?:号码|号)\s*[:：]?\s*(\d{8,20})(?!\d)', line)
            if number:
                offer('invoice_no', number[1], *source)
            issued = re.search(r'开票日期\s*[:：]?\s*(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})', line)
            if issued:
                try:
                    offer('issue_date', date(*map(int, issued.groups())).isoformat(), *source)
                except ValueError:
                    result['warnings'].append('开票日期无法验证，请按原件填写。')
            if '增值税专用发票' in line:
                offer('invoice_type', 'special', *source)
            elif '普通发票' in line:
                offer('invoice_type', 'ordinary', *source)

            if '购买方' in line or '购方' in line:
                party = 'buyer'
            elif '销售方' in line or '销方' in line:
                party = 'seller'
            if party:
                name = re.search(r'(?:名\s*称)\s*[:：]\s*(.+?)(?=\s{2,}|纳税人识别号|统一社会信用代码|$)', line)
                if name:
                    offer(party + '_name', name[1].strip(), *source)
                tax_id = re.search(r'(?:纳税人识别号|统一社会信用代码)\s*[:：]?\s*([A-Z0-9]{15,20})', line)
                if tax_id:
                    offer(party + '_tax_id', tax_id[1], *source)

            if '价税合计' in line or '（小写）' in line or '(小写)' in line:
                amount = re.search(r'(?:小写[）)]?\s*[:：]?\s*|价税合计\s*[:：]\s*)[¥￥]?\s*(' + MONEY + ')', line)
                if amount:
                    offer('amount_with_tax', _money(amount[1]), *source)
            elif re.match(r'^合\s*计\s*[:：]?\s*[¥￥]', line):
                amounts = re.findall(r'[¥￥]\s*(' + MONEY + ')', line)
                if len(amounts) == 2:
                    offer('amount_without_tax', _money(amounts[0]), *source)
                    offer('tax_amount', _money(amounts[1]), *source)
            for label, field in (('不含税合计', 'amount_without_tax'), ('税额合计', 'tax_amount')):
                match = re.search(label + r'\s*[:：]?\s*[¥￥]?\s*(' + MONEY + ')', line)
                if match:
                    offer(field, _money(match[1]), *source)

            # 明细从右侧固定价税列识别；无法拆分的行仅保留原文，不猜列。
            tokens = raw.split()
            if line.startswith('*') and len(tokens) >= 7:
                try:
                    rate = tokens[-2]
                    if rate.endswith('%'):
                        row = {
                            'name': ' '.join(tokens[:-7]) or tokens[0],
                            'specification': tokens[-7], 'unit': tokens[-6],
                            'quantity': str(Decimal(tokens[-5])), 'unit_price': str(Decimal(tokens[-4].replace(',', ''))),
                            'amount_without_tax': _money(tokens[-3]),
                            'tax_rate': str(Decimal(rate[:-1]) / 100), 'tax_amount': _money(tokens[-1]),
                            'page': source[0], 'text': raw,
                        }
                        result['items'].append(row)
                except (InvalidOperation, ValueError):
                    result['warnings'].append('部分明细列未能拆分，请核对原件。')

    for name, values in candidates.items():
        if len({entry['value'] for entry in values}) == 1:
            result['fields'][name] = values[0]
        else:
            result['warnings'].append(f'字段{name}存在多个不同候选，未自动选择，请核对原件。')
    rates = {item['tax_rate'] for item in result['items']}
    if len(rates) == 1:
        first = result['items'][0]
        offer_value = {'value': first['tax_rate'], 'page': first['page'], 'text': first['text']}
        result['fields']['tax_rate'] = offer_value
    elif len(rates) > 1:
        result['warnings'].append('存在多种税率，已保留逐行税额，不能用单一税率代替整票。')
    expected = {'invoice_no', 'issue_date', 'buyer_name', 'seller_name', 'amount_without_tax', 'tax_amount', 'amount_with_tax'}
    if expected <= result['fields'].keys() and result['items']:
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
    if result['items']:
        for key in ('amount_without_tax', 'tax_amount'):
            if key in fields and sum(Decimal(item[key]) for item in result['items']) != Decimal(fields[key]['value']):
                result['status'] = 'partial'
                result['warnings'].append('已提取的明细与票面合计不一致，可能有遗漏行，请核对原件。')
                break
    return result

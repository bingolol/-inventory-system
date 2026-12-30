"""验证助手发票工具使用真实票面数据，不再生成模拟票号。"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from test_support.runtime import OwnedTestWorkspace


SETUP = """
import json, sys
from fastapi.testclient import TestClient
from main import app
import database
from tests.factories import ensure_default_account
from test_support.auth import ensure_test_admin, login_test_mcp_host
database.set_maintenance_mode(True)
database.Base.metadata.create_all(database.get_engine())
try:
    db = database.SessionLocal()
    ensure_default_account(db, account_id=1, name='tool-contract', code='tool-contract')
    ensure_test_admin(db, account_id=1)
    db.close()
finally:
    database.set_maintenance_mode(False)
client = TestClient(app)
identity = client.get('/api/health').json()['identity']
headers = {'X-Instance-ID': identity['instance_id'], 'X-Operator': 'user', **login_test_mcp_host(client, identity['instance_id'])}
from mcp_server import tools
book = tools.get_connection_context({})['accounts'][0]
headers.update({'X-Account-ID': str(book['id']), 'X-Ledger-UID': book['ledger_uid']})
tools.set_current_account({'account_id': book['id'], 'instance_id': identity['instance_id'], 'ledger_uid': book['ledger_uid']})
tools.setup_basic_data({
    'products': [
        # 主数据与布尔真相源必须显式给：MCP 不再替助手猜「商品」「个」「追踪库存」（#242）
        {'name': '服务样例', 'sku': 'SERV-01', 'category': '服务', 'unit': '次',
         'track_inventory': False},
        {'name': '服务样例二', 'sku': 'SERV-02', 'category': '服务', 'unit': '次',
         'track_inventory': False},
    ],
    'customers': ['客户甲'],
    'suppliers': ['供应商甲'],
})
product_ids = [item['id'] for item in tools.list_products({})['products']]
product_id = product_ids[0]
"""


def _sale_args(**overrides):
    base = {

        "certification_status": 'n_a', "is_red_invoice": False,
        "customer_name": "客户甲",
        "sale_date": "2026-09-30",
        "issue_date": "2026-10-08",
        "invoice_no": "REAL-0001",
        "invoice_type": "ordinary",
        "amount_with_tax": "1010.00",
        "tax_amount": "10.00",
        "items": [{
            "product_id": None,
            "quantity": 1,
            "unit_price": "1000.00",
            "tax_rate": "0.01",
        }],
    }
    base.update(overrides)
    return base


class InvoiceToolContractTests(unittest.TestCase):
    def run_scenario(self, scenario):
        with OwnedTestWorkspace() as runtime:
            root = Path(__file__).resolve().parents[2]
            result = subprocess.run(
                [sys.executable, "-c", SETUP + scenario], cwd=root,
                env={**runtime.environment(),
                     "PYTHONPATH": str(root / "backend"), "PYTHONIOENCODING": "utf-8",
                     "MCP_ACCOUNT_ID": "", "MCP_INSTANCE_ID": ""},
                capture_output=True, text=True, encoding="utf-8", timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            marker = "RESULT:"
            payloads = [line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)]
            self.assertEqual(len(payloads), 1, result.stdout + result.stderr)
            return json.loads(payloads[0])

    def test_missing_invoice_number_is_rejected(self):
        """助手必须传入真实票号，不能由系统生成"""
        result = self.run_scenario("""
args = {
    'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-08',
    'amount_with_tax': '1010.00', 'tax_amount': '10.00',
    'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '1000.00', 'tax_rate': '0.01'}],
    'payment_method': 'company',
}
try:
    tools.create_sale_order_with_invoice(args)
except Exception as error:
    assert error.data['field'] == 'invoice_no'
    assert error.action_data['fields'] == ['invoice_no']
    payload = {'field': error.data['field'], 'action_fields': error.action_data['fields']}
else:
    raise AssertionError('缺少真实票号仍被接受')
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["field"], "invoice_no")
        self.assertEqual(result["action_fields"], ["invoice_no"])

    def test_face_values_and_business_date_are_preserved(self):
        """票号、开票日期、税额保持票面值；业务日期不作为开票日期"""
        result = self.run_scenario("""
result = tools.create_sale_order_with_invoice({
    'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-08',
    'invoice_no': 'REAL-0001', 'invoice_type': 'ordinary',
    'amount_with_tax': '1010.00', 'tax_amount': '10.00',
    'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '1000.00', 'tax_rate': '0.01'}],
    'payment_method': 'company',
})
assert result['ok'] is True, result
assert result['invoice_id'], result
assert result['already_posted'] is False, result

import models, database
db = database.SessionLocal()
invoice = db.query(models.Invoice).filter(models.Invoice.invoice_no == 'REAL-0001').first()
assert invoice is not None
assert invoice.issue_date_l1.strftime('%Y-%m-%d') == '2026-10-08'
assert str(invoice.tax_amount_l1) == '10.00'
assert str(invoice.amount_without_tax_l1) == '1000.00'
intake = db.query(models.InvoiceIntake).filter(models.InvoiceIntake.invoice_id == invoice.id).first()
assert intake is not None and intake.status == 'posted'
order = db.query(models.SaleOrder).filter(models.SaleOrder.id == invoice.related_order_id).first()
assert order is not None
assert order.sale_date_l1.strftime('%Y-%m-%d') == '2026-09-30', order.sale_date_l1
payload = {
    'issue_date': invoice.issue_date_l1.strftime('%Y-%m-%d'),
    'tax_amount': str(invoice.tax_amount_l1),
    'amount_without_tax': str(invoice.amount_without_tax_l1),
    'intake_status': intake.status,
    'sale_date': order.sale_date_l1.strftime('%Y-%m-%d'),
}
db.close()
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["issue_date"], "2026-10-08")
        self.assertEqual(result["tax_amount"], "10.00")
        self.assertEqual(result["amount_without_tax"], "1000.00")
        self.assertEqual(result["intake_status"], "posted")
        self.assertEqual(result["sale_date"], "2026-09-30")

    def test_same_real_invoice_number_is_not_posted_twice(self):
        """同一真实票号重复提交只关联已有业务"""
        result = self.run_scenario("""
args = {
    'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-08',
    'invoice_no': 'REAL-0002', 'invoice_type': 'ordinary',
    'amount_with_tax': '1010.00', 'tax_amount': '10.00',
    'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '1000.00', 'tax_rate': '0.01'}],
    'payment_method': 'company',
}
first = tools.create_sale_order_with_invoice(args)
second = tools.create_sale_order_with_invoice(args)
assert second['already_posted'] is True, second
assert second['invoice_id'] == first['invoice_id']

import models, database
db = database.SessionLocal()
payload = {
    'already_posted': second['already_posted'],
    'same_invoice': second['invoice_id'] == first['invoice_id'],
    'invoice_count': db.query(models.Invoice).filter(models.Invoice.invoice_no == 'REAL-0002').count(),
}
db.close()
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertTrue(result["already_posted"])
        self.assertTrue(result["same_invoice"])
        self.assertEqual(result["invoice_count"], 1)

    def test_mixed_tax_rates_keep_face_tax_amount(self):
        """混合税率按行保留，整张税额使用票面输入"""
        result = self.run_scenario("""
# 混合 13%/1% 税率只可能出现在一般纳税人段；小规模专票仅 1%/3%（SS-D02）
account_id = tools.get_connection_context({})['accounts'][0]['id']
switched = client.put(f'/api/accounts/{account_id}', json={
    'name': 'tool-contract', 'taxpayer_type': 'general',
    'effective_date': '2026-01-01', 'basis': '测试：一般纳税人段'}, headers=headers)
assert switched.status_code == 200, switched.text
result = tools.create_sale_order_with_invoice({
    'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-09',
    'invoice_no': 'REAL-0003', 'invoice_type': 'special',
    'amount_with_tax': '1070.00', 'tax_amount': '70.00',
    'payment_method': 'company',
    'items': [
        {'product_id': product_ids[0], 'quantity': 1, 'unit_price': '500.00', 'tax_rate': '0.13', 'tax_amount': '65.00'},
        {'product_id': product_ids[1], 'quantity': 1, 'unit_price': '500.00', 'tax_rate': '0.01', 'tax_amount': '5.00'},
    ],
})
assert result['ok'] is True, result

import models, database
db = database.SessionLocal()
invoice = db.query(models.Invoice).filter(models.Invoice.invoice_no == 'REAL-0003').first()
assert str(invoice.tax_amount_l1) == '70.00'
# 税率列精度为三位小数（支持 1.5% 征收率），读回可能带尾零，按数值而非字符串比较
rates = sorted(item.tax_rate_l1 for item in invoice.items)
assert [str(rate.normalize()) for rate in rates] == ['0.01', '0.13'], rates
payload = {'tax_amount': str(invoice.tax_amount_l1), 'rates': [str(rate.normalize()) for rate in rates]}
db.close()
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["tax_amount"], "70.00")
        self.assertEqual(result["rates"], ["0.01", "0.13"])

    def test_item_total_must_match_face_amount(self):
        """明细不含税合计与票面不一致时拒绝，避免静默改数"""
        result = self.run_scenario("""
try:
    tools.create_sale_order_with_invoice({
        'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-08',
        'invoice_no': 'REAL-0004', 'invoice_type': 'ordinary',
        'amount_with_tax': '1010.00', 'tax_amount': '10.00',
        'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '900.00', 'tax_rate': '0.01'}],
        'payment_method': 'company',
    })
except Exception as error:
    assert '不一致' in str(error), str(error)
    payload = {'message': str(error)}
else:
    raise AssertionError('明细与票面不一致仍被接受')
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertIn("不一致", result["message"])

    def test_dry_run_does_not_write(self):
        """dry_run 只预演，不产生发票或收件"""
        result = self.run_scenario("""
result = tools.create_sale_order_with_invoice({
    'customer_name': '客户甲', 'sale_date': '2026-09-30', 'issue_date': '2026-10-08',
    'invoice_no': 'REAL-0005', 'invoice_type': 'ordinary',
    'amount_with_tax': '1010.00', 'tax_amount': '10.00',
    'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '1000.00', 'tax_rate': '0.01'}],
    'payment_method': 'company',
    'dry_run': True,
})
assert result.get('dry_run') is True, result

import models, database
db = database.SessionLocal()
payload = {
    'dry_run': result.get('dry_run'),
    'invoice_count': db.query(models.Invoice).filter(models.Invoice.invoice_no == 'REAL-0005').count(),
    'intake_count': db.query(models.InvoiceIntake).filter(models.InvoiceIntake.invoice_no == 'REAL-0005').count(),
}
db.close()
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["invoice_count"], 0)
        self.assertEqual(result["intake_count"], 0)

    def test_purchase_tool_preserves_business_and_issue_dates(self):
        """采购工具同样保留真实票面与独立业务日期"""
        result = self.run_scenario("""
result = tools.create_purchase_order_with_invoice({
    'supplier_name': '供应商甲', 'purchase_date': '2026-09-29', 'issue_date': '2026-10-07',
    'invoice_no': 'REAL-IN-0001', 'invoice_type': 'ordinary',
    'amount_with_tax': '505.00', 'tax_amount': '5.00',
    'items': [{'product_id': product_id, 'quantity': 1, 'unit_price': '500.00', 'tax_rate': '0.01'}],
    'payment_method': 'company',
})
assert result['ok'] is True, result
assert result['purchase_order_id'], result

import models, database
db = database.SessionLocal()
invoice = db.query(models.Invoice).filter(models.Invoice.invoice_no == 'REAL-IN-0001').first()
assert invoice.issue_date_l1.strftime('%Y-%m-%d') == '2026-10-07'
order = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == invoice.related_order_id).first()
assert order.purchase_date_l1.strftime('%Y-%m-%d') == '2026-09-29', order.purchase_date_l1
payload = {
    'issue_date': invoice.issue_date_l1.strftime('%Y-%m-%d'),
    'purchase_date': order.purchase_date_l1.strftime('%Y-%m-%d'),
}
db.close()
sys.stdout.write('RESULT:' + json.dumps(payload, ensure_ascii=False) + '\\n')
""")
        self.assertEqual(result["issue_date"], "2026-10-07")
        self.assertEqual(result["purchase_date"], "2026-09-29")


if __name__ == "__main__":
    unittest.main()

"""全部知识规则目录；导入时即校验，seed 只认这一份。"""
from knowledge.account_catalog import ACCOUNT_RULES
from knowledge.report_catalog import REPORT_RULES
from knowledge.spec import validate_catalog
from knowledge.tax_catalog import TAX_RULES

RULE_CATALOG = validate_catalog(REPORT_RULES + ACCOUNT_RULES + TAX_RULES)

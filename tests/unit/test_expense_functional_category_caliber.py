"""#131 费用功能分类四处口径一致性：枚举真相源 = 收件 schema = MCP 工具 schema = 422 映射 = 前端下拉。"""
from pathlib import Path
from typing import Literal, get_args, get_origin

from enums import ALL_ENUMS, EXPENSE_FUNCTIONAL_CATEGORIES
from main import FIELD_ENUM_MAP
from models import Expense
from schemas.intake_business import BusinessFacts

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DROPDOWNS = ('frontend/src/views/Expenses.vue',
                      'frontend/src/components/IntakeBusiness.vue')
HARDCODED_OPTION_MARKERS = ('<el-option label="管理费用"', "options([['管理费用'")


def _literal_values(annotation) -> set:
    for arg in get_args(annotation):
        if get_origin(arg) is Literal:
            return set(get_args(arg))
    return set()


def test_intake_fact_schema_literal_matches_enum():
    assert _literal_values(BusinessFacts.model_fields['functional_category'].annotation) == set(
        EXPENSE_FUNCTIONAL_CATEGORIES)


def test_mcp_create_expense_tool_schema_matches_enum():
    template = next(t for t in _tool_templates() if t['name'] == 'create_expense')
    assert template['inputSchema']['properties']['functional_category']['enum'] == EXPENSE_FUNCTIONAL_CATEGORIES


def test_validation_error_handler_maps_field_to_enum():
    assert FIELD_ENUM_MAP['functional_category'] == 'expense_functional_categories'
    assert ALL_ENUMS['expense_functional_categories'] == EXPENSE_FUNCTIONAL_CATEGORIES


def test_model_column_comment_lists_four_legal_values():
    comment = Expense.__table__.columns['functional_category'].comment
    assert all(value in comment for value in EXPENSE_FUNCTIONAL_CATEGORIES), comment


def test_frontend_dropdowns_read_shared_enum_store():
    for relative_path in FRONTEND_DROPDOWNS:
        source = (REPO_ROOT / relative_path).read_text(encoding='utf-8')
        assert 'expenseFunctionCategoryOptions' in source, relative_path
        assert not [marker for marker in HARDCODED_OPTION_MARKERS if marker in source], relative_path


def _tool_templates():
    from mcp_server.tools import TOOL_TEMPLATES
    return TOOL_TEMPLATES

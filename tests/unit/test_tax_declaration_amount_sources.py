"""Tax declaration amounts must come from the declaration, not ORM defaults."""
import pytest

from models_finance import SurchargeDeclaration, VATDeclaration


@pytest.mark.parametrize(("model", "fields"), [
    (VATDeclaration, ("total_revenue_l1", "output_tax_l1", "input_tax_l1",
                      "vat_payable_l1", "carry_forward_l1")),
    (SurchargeDeclaration, ("vat_payable_l1", "urban_construction_tax_l1",
                            "education_surcharge_l1", "local_education_surcharge_l1", "total_l1")),
])
def test_external_tax_amounts_have_no_invented_defaults(model, fields):
    for name in fields:
        column = model.__table__.columns[name]
        assert column.default is None and column.server_default is None, name
    missing = model()
    explicit_zero = model(**{name: 0 for name in fields})
    assert all(getattr(missing, name) is None for name in fields)
    assert all(getattr(explicit_zero, name) == 0 for name in fields)

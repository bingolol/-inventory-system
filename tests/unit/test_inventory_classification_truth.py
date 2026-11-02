"""库存准入只相信流水，即使缓存损坏也不改变结论。"""
from decimal import Decimal
import pytest
from models import Inventory, StockMove
from crud.inventory_classification import inventory_classification_state
from domain.inventory_classification import require_inventory_classification
from errors import BusinessError


@pytest.mark.parametrize('actual,cached,blocked', [(2, 0, True), (0, 2, False)])
def test_material_admission_uses_moves_not_cache(db, actual, cached, blocked):
    db.add(Inventory(account_id=1, product_id=1, quantity_l4=cached))
    db.add(StockMove(account_id=1, product_id=1, quantity_l1=actual,
                     source_type='adjustment', source_id=1))
    db.add(StockMove(account_id=2, product_id=1, quantity_l1=99,
                     source_type='adjustment', source_id=2))
    db.flush()
    codes, quantities = inventory_classification_state(db, 1, [1])
    if blocked:
        with pytest.raises(BusinessError) as error:
            require_inventory_classification(codes, quantities, '1403')
        assert error.value.code.value == 'INTAKE_CLASSIFICATION_CONFLICT'
    else:
        assert require_inventory_classification(codes, quantities, '1403') is None
    assert quantities[1] == Decimal(actual)

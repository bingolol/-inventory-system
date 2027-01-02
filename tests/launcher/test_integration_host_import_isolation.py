"""The integration host can be collected without creating a business ledger."""
import logging
import os
from pathlib import Path
import sys

from test_support.runtime import run_owned_synthetic_child

logger = logging.getLogger(__name__)


def test_integration_collection_only_creates_private_schema():
    process = run_owned_synthetic_child(__file__)
    assert process.returncode == 0, process.stdout + process.stderr
    assert "INTEGRATION_COLLECT_SCHEMA_ONLY" in process.stderr


def _synthetic_child():
    import workspace
    assert workspace.get_test_run_id() == os.environ["INVENTORY_TEST_RUN_ID"]
    root = Path(os.environ["INVENTORY_WORKSPACE"]).resolve()
    workspace.ensure_workspace()
    from tests.integration import conftest as integration_host
    import database
    from models import Account, OperationLog, UserToken
    assert database.get_engine() is integration_host._temp_engine
    assert Path(database.get_engine().url.database).resolve().is_relative_to(root / "tmp")
    # Import was not an implicit test-user or business-ledger bootstrap.
    with database.SessionLocal() as session:
        assert session.query(Account).count() == 0
        assert session.query(OperationLog).count() == 0
        assert session.query(UserToken).count() == 0
    logger.info("INTEGRATION_COLLECT_SCHEMA_ONLY")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    assert sys.argv[1:] == ["--synthetic-child"]
    _synthetic_child()

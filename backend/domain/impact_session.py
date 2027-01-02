"""Physical transaction context shared by the UOW and its DML observer."""
from contextvars import ContextVar

active_uow_session = ContextVar("active_unit_of_work_session", default=None)

IMPACT_FRAME_KEY = "_uow_impact_frame"
IMPACT_ENVELOPE_KEY = "_uow_impact_envelope"


def active_impact_session(connection):
    """Link actual SQL execution to the same active Session and physical connection."""
    db = active_uow_session.get()
    if db is None or (db.info.get(IMPACT_FRAME_KEY) is None and db.info.get(IMPACT_ENVELOPE_KEY) is None):
        return None
    bound = db.info.get("_uow_physical_connection")
    actual = connection.connection.dbapi_connection
    return db if bound is not None and bound is actual else None

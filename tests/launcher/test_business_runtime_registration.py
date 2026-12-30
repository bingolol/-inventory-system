"""A pristine business host must register all canonical listeners exactly once."""
from pathlib import Path
import subprocess
import sys

from test_support.runtime import OwnedTestWorkspace


def test_independent_business_runtime_registration_is_idempotent():
    root = Path(__file__).resolve().parents[2]
    script = """
from concurrent.futures import ThreadPoolExecutor
from commands.runtime import initialize_business_runtime
from events import get_handlers

# No FastAPI app/lifespan is invoked here. The same registration seam is used
# by every real host, including standalone stdio and the common dispatcher.
with ThreadPoolExecutor(max_workers=3) as pool:
    list(pool.map(lambda _: initialize_business_runtime(), range(6)))
from handlers import EVENT_LOG_RULES
from commands import get_registered_commands

def snapshot(event):
    return tuple((entry.name,entry.priority) for entry in get_handlers(event))

for kind in ("sale","purchase"):
    assert snapshot(kind+"_order.created") == (
        ("handle_"+kind+"_order_created_inventory",10),
        ("handle_"+kind+"_order_created_finance",30),
        ("_log_"+kind+"_order_created",100),
    ), snapshot(kind+"_order.created")
for event,_,_,_ in EVENT_LOG_RULES:
    assert sum(name=="_log_"+event.replace(".","_") for name,_ in snapshot(event))==1
for event in ("report_version.created","todo.decided","business_fact.recorded",
              "recurring_plan.created","recurring_plan_period.decided",
              "recurring_plan_expense.linked","recurring_plan_expense.unlinked"):
    assert len(snapshot(event))==1, snapshot(event)
events=[entry[0] for entry in EVENT_LOG_RULES]
before=[snapshot(event) for event in events]
commands=set(get_registered_commands())
initialize_business_runtime()
initialize_business_runtime()
assert [snapshot(event) for event in events]==before
assert set(get_registered_commands())==commands
"""
    with OwnedTestWorkspace() as workspace:
        result = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=root,
            env={**workspace.environment(), "PYTHONPATH": str(root/"backend")},
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr

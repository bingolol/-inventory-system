"""A pristine business host must register all canonical listeners exactly once."""
from pathlib import Path
import ast
import asyncio
import json
import os
import subprocess
import sys

from test_support.runtime import OwnedTestWorkspace


def _expected_source_registrations():
    """Static evidence only: never import a route or domain to populate the registry."""
    backend = Path(__file__).resolve().parents[2] / "backend"
    declarations = []
    for path in sorted((backend / "commands").rglob("*.py")):
        module = ".".join(path.relative_to(backend).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if not isinstance(node, ast.ClassDef):
                continue
            for decorator in node.decorator_list:
                if not (isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Name) and decorator.func.id == "register"):
                    continue
                assert len(decorator.args) == 1 and isinstance(decorator.args[0], ast.Name), (
                    f"无法明确识别真实命令注册: {path} {node.name}")
                declarations.append((decorator.args[0].id, module, node.name))
    assert len(declarations) >= 100 and len(declarations) == len(set(declarations))
    return {tuple(row) for row in declarations}


def _assert_exact_registry(actual):
    expected = _expected_source_registrations()
    found = {tuple(row) for row in actual}
    assert len(actual) == len(found)
    assert found == expected, (f"缺失命令: {sorted(expected - found)}; "
                               f"额外或错误注册: {sorted(found - expected)}")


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
for event in ("todo.decided","business_fact.recorded",
              "recurring_plan.created","recurring_plan_expense.linked"):
    assert len(snapshot(event))==1, snapshot(event)
events=[entry[0] for entry in EVENT_LOG_RULES]
before=[snapshot(event) for event in events]
commands=set(get_registered_commands())
initialize_business_runtime()
initialize_business_runtime()
assert [snapshot(event) for event in events]==before
assert set(get_registered_commands())==commands
import json
print("REGISTERED_COMMANDS_JSON " + json.dumps(sorted(
    (cmd.__name__, handler.__module__, handler.__name__)
    for cmd, handler in get_registered_commands().items())))
"""
    with OwnedTestWorkspace() as workspace:
        result = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=root,
            env={**workspace.environment(), "PYTHONPATH": str(root/"backend")},
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        records = [line.removeprefix("REGISTERED_COMMANDS_JSON ")
                   for line in result.stdout.splitlines() if line.startswith("REGISTERED_COMMANDS_JSON ")]
        assert len(records) == 1, result.stdout
        _assert_exact_registry(json.loads(records[0]))


def _host_environment(workspace):
    root = Path(__file__).resolve().parents[2]
    return {**workspace.environment(), "PYTHONPATH": os.pathsep.join((str(root / "backend"), str(root)))}


def _assert_host_capture(path):
    capture = json.loads(path.read_text(encoding="utf-8"))
    _assert_exact_registry(capture["startup"])
    assert capture["reinitialized"] == capture["startup"]


def test_http_startup_registers_exact_source_commands_without_order_dependence():
    root = Path(__file__).resolve().parents[2]
    with OwnedTestWorkspace() as workspace:
        path = workspace.root / "command-registry.json"
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--http-registry-probe", str(path)],
            cwd=root, env=_host_environment(workspace), capture_output=True,
            text=True, encoding="utf-8", timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_host_capture(path)


def test_mcp_stdio_startup_registers_exact_source_commands_without_http():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = Path(__file__).resolve().parents[2]
    with OwnedTestWorkspace() as workspace:
        path = workspace.root / "command-registry.json"

        async def probe():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", str(Path(__file__).resolve()), "--mcp-registry-probe", str(path)],
                cwd=str(root), env=_host_environment(workspace),
            )
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await asyncio.wait_for(session.initialize(), timeout=120)
                    tools = await asyncio.wait_for(session.list_tools(), timeout=30)
                    assert any(tool.name == "get_connection_context" for tool in tools.tools)
                    _assert_host_capture(path)

        asyncio.run(probe())


def _record_initialized_registry(path):
    from commands.base import get_registered_commands
    from commands.runtime import initialize_business_runtime

    def entries():
        return sorted((cmd.__name__, handler.__module__, handler.__name__)
                      for cmd, handler in get_registered_commands().items())

    startup = entries()
    initialize_business_runtime()
    initialize_business_runtime()
    path.write_text(json.dumps({"startup": startup, "reinitialized": entries()}), encoding="utf-8")


def _run_host_probe(mode, destination):
    import workspace

    root = Path(os.environ["INVENTORY_WORKSPACE"]).resolve()
    path = Path(destination).resolve()
    assert path.parent == root and workspace.get_test_run_id() == os.environ["INVENTORY_TEST_RUN_ID"]
    if mode == "--http-registry-probe":
        from fastapi.testclient import TestClient
        from main import app

        # Invoke the real HTTP lifespan and a public health request; not merely
        # importing main to artificially inflate the standalone registry.
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            _record_initialized_registry(path)
    elif mode == "--mcp-registry-probe":
        from mcp_server import server as entry

        original = entry.server.run

        async def capture_and_serve(*args, **kwargs):
            # This wrapper runs after real main() finishes startup. Continue
            # directly into the unmodified SDK protocol implementation.
            _record_initialized_registry(path)
            return await original(*args, **kwargs)

        entry.server.run = capture_and_serve
        asyncio.run(entry.main())
    else:
        raise AssertionError(mode)


if __name__ == "__main__":
    assert len(sys.argv) == 3
    _run_host_probe(sys.argv[1], sys.argv[2])
